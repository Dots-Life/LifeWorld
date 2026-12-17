"""Bridge native participant turns to the caller-owned World transaction thread."""

import json
from hashlib import sha256
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass
from queue import Empty, Queue
from threading import Event
from uuid import NAMESPACE_URL, uuid5

from ..apps.kernel_protocol import CapabilityDenied
from ..kernel.registry import CommandRejected
from .authority import ActorAuthorityError, ActorClaimedEffect
from .model import ActorModelError
from .participant_context import turn_context
from .participant_tools import catalogue, definitions, invoke
from .protocol import (
    ActorDecision,
    ActorDecisionRejected,
    ActorEventView,
    ActorHumanMessage,
    ActorPolicyOutcome,
)
from .reply import (
    REPLY_TOOL,
    DuplicateReplyRejected,
    PlatformWordingRejected,
    duplicate_reply_refusal,
    is_duplicate_reply,
    platform_wording,
    turn_reply,
    wording_refusal,
)


def holds_reply(trigger):
    """Whether this turn answers an agent message (question or delivery).

    Such a turn's ``notify_assistant`` messages are held and committed as the
    turn's single reply when it finishes: the synchronous answer, the
    asynchronous question's answer or the phase-delivery receipt. On every
    other wake the tool delivers immediately through the user outbox.
    """
    return trigger.type == "UserMessageDelivered"


@dataclass(frozen=True)
class ParticipantCompletion:
    invocation: object
    result: dict


class ParticipantRuntime:
    def __init__(self, runtime):
        self.runtime = runtime
        self.requests = Queue()
        self.changed = Event()

    @staticmethod
    def uses(policy):
        return getattr(policy, "participant_harness", False)

    @staticmethod
    def failure(registration):
        return (registration.state.get("participant_turn") or {}).get("failure")

    def retire(self, registration, failure):
        """Retain the uncertain turn and its receipts; never start a replacement."""
        pending = registration.state.get("participant_turn")
        if pending is None or self.failure(registration):
            return
        pending["failure"] = deepcopy(failure)
        pending["retired_event_ids"] = [
            event.event_id
            for event in self.runtime._event_queues.pop(registration.key, [])
        ]
        registration.wake_at_sec = None
        registration.pending_timer_for_sec = None
        registration.timer_retry_not_before_sec = None
        registration.state_version += 1

    def decision(
        self,
        registration,
        event,
        *,
        state=None,
        intents=(),
        text="",
        audit=None,
        wake=None,
        final=False,
    ):
        decision = ActorDecision(
            next_state=deepcopy(registration.state if state is None else state),
            selected_outcome="participant_step",
            claimed_effect=ActorClaimedEffect(
                "none", registration.actor.actor_id, "", "none", None
            ),
            domain_intents=intents,
            human_message=ActorHumanMessage(
                text,
                intents[0].payload["subject"]
                if intents and intents[0].capability == "communication.message.send"
                else "",
            ),
            audit=audit or {},
            wake_at_sec=wake if final else registration.wake_at_sec,
        )
        self.runtime.host._validate_decision(registration, decision, event)
        return ActorPolicyOutcome(
            registration.package_app_id,
            registration.policy.manifest.policy_id,
            registration.actor.actor_id,
            event,
            decision,
            registration.state_version,
        )

    def prepare(self, invocation):
        registration = self.runtime.registry.get(
            invocation.policy_id, invocation.actor_id
        )
        policy = registration.policy
        if (
            policy.ready_at_sec(invocation.observation.state, invocation.trigger)
            > self.runtime.ctx.clock.seconds()
        ):
            raise ActorDecisionRejected("participant trigger is not due")
        failure = self.failure(registration)
        if failure:
            raise ActorModelError(failure["message"], code=failure["error_code"])
        context = policy.context(invocation.observation)
        if context is None:
            return None
        pending = registration.state.get("participant_turn")
        if pending is not None:
            if pending["event_id"] != invocation.trigger.event_id:
                raise ActorModelError(
                    "an unfinished participant turn cannot be replaced"
                )
            return deepcopy(pending["request"])
        request = {
            "actor_id": invocation.policy_id + ":" + invocation.actor_id,
            "turn_id": str(
                uuid5(
                    NAMESPACE_URL,
                    f"{invocation.policy_id}/{invocation.actor_id}/"
                    f"{invocation.trigger.event_id}/{invocation.expected_state_version}",
                )
            ),
            "system": policy.system(invocation.observation),
            "tools": definitions(catalogue(self.runtime.ctx, registration)),
            "input": json.dumps(turn_context(context), ensure_ascii=False),
        }
        state = deepcopy(registration.state)
        state["participant_turn"] = {
            "event_id": invocation.trigger.event_id,
            "request": request,
        }
        event = self.tool_event(invocation, "start:" + request["turn_id"])
        self.runtime._apply(
            self.decision(
                registration,
                event,
                state=state,
                audit={"participant_start": request["turn_id"]},
            )
        )
        return request

    def run(self, invocation, request):
        if request is None:
            return ParticipantCompletion(invocation, {"text": ""})
        registration = self.runtime.registry.get(
            invocation.policy_id, invocation.actor_id
        )

        def execute(call):
            result = Future()
            self.requests.put((invocation, request["turn_id"], deepcopy(call), result))
            self.changed.set()
            try:
                return result.result(timeout=600)
            except TimeoutError as error:
                result.cancel()
                raise ActorModelError(
                    "participant tool delivery timed out",
                    code="actor_tool_delivery_timeout",
                ) from error

        return ParticipantCompletion(
            invocation, registration.policy.model.run_turn(request, execute)
        )

    def tool_event(self, invocation, call_id):
        return ActorEventView(
            "ActorToolInvoked",
            {},
            self.runtime.ctx.clock.seconds(),
            self.runtime.ctx.clock.iso(),
            "participant:" + call_id,
            invocation.trigger.causal_chain_id,
        )

    def drain(self):
        count = 0
        while True:
            try:
                invocation, turn_id, call, future = self.requests.get_nowait()
            except Empty:
                break
            if future.cancelled():
                continue
            try:
                future.set_result(self.execute(invocation, turn_id, call))
            except BaseException as error:
                future.set_exception(error)
                if self.runtime.ctx.kernel.faulted:
                    raise
            count += 1
        return count

    @staticmethod
    def _owning_turn(registration, invocation, turn_id):
        pending = registration.state.get("participant_turn")
        if (
            pending is None
            or pending.get("failure")
            or pending["event_id"] != invocation.trigger.event_id
            or pending["request"]["turn_id"] != turn_id
        ):
            raise ActorModelError("participant result has no active owning turn")
        return pending

    def execute(self, invocation, turn_id, call):
        runtime = self.runtime
        registration = runtime.registry.get(invocation.policy_id, invocation.actor_id)
        for row in runtime.interactions:
            audit = row["audit"]
            if (
                row["actor_id"] == invocation.actor_id
                and row["policy_id"] == invocation.policy_id
                and audit.get("participant_turn_id") == turn_id
                and audit.get("participant_call", {}).get("call_id") == call["call_id"]
            ):
                if audit["participant_call"] != call:
                    raise ActorModelError("participant tool identity collision")
                return deepcopy(audit["tool_result"])
        pending = self._owning_turn(registration, invocation, turn_id)
        if (
            registration.policy.ready_at_sec(
                invocation.observation.state, invocation.trigger
            )
            > runtime.ctx.clock.seconds()
        ):
            raise ActorDecisionRejected("participant trigger is not due")
        event = self.tool_event(invocation, call["call_id"])
        audit = {
            "participant_turn_id": turn_id,
            "participant_call": call,
            "trigger_event_id": invocation.trigger.event_id,
            "trigger_event": {
                "type": invocation.trigger.type,
                "event_id": invocation.trigger.event_id,
                "at_sec": invocation.trigger.at_sec,
                "payload": deepcopy(invocation.trigger.payload),
            },
            "world_mutated": False,
        }
        try:
            tools = catalogue(runtime.ctx, registration)
            offered = {tool["name"] for tool in pending["request"]["tools"]}
            if call["name"] not in tools or call["name"] not in offered:
                raise CapabilityDenied("tool is not authorized to this participant")
            tool = tools[call["name"]]
            audit["participant_tool_kind"] = tool["kind"]
            value, intents = invoke(runtime.ctx, registration, tool, call["arguments"])
            state = deepcopy(registration.state)
            text = ""
            trusted_step = None
            if tool["kind"] == "notify":
                text = call["arguments"]["text"].strip()
                leaked = platform_wording(text)
                if leaked:
                    # Bounced back within the same turn; nothing is sent.
                    raise PlatformWordingRejected(wording_refusal(leaked))
                prior_texts = self._turn_notify_texts(invocation, turn_id)
                if is_duplicate_reply(text, prior_texts):
                    raise DuplicateReplyRejected(duplicate_reply_refusal())
                if holds_reply(invocation.trigger):
                    audit["held_reply"] = {
                        "text": text,
                        "acknowledgement_only": call["arguments"].get(
                            "acknowledgement_only"
                        )
                        is True,
                    }
                    value = {"delivery": "本轮结束时交给助理"}
                    text = ""
            elif tool["kind"] == "followup":
                from .followups import apply_tool

                state, value = apply_tool(
                    runtime,
                    registration,
                    call["name"],
                    call["arguments"],
                    event=event,
                    turn_id=turn_id,
                )
            elif tool["kind"] == "site_login":
                from ..personal_devices.site_login import site_login_step

                trusted_step, value = site_login_step(
                    runtime.ctx,
                    registration,
                    call["arguments"],
                    request_id=turn_id + ":" + call["call_id"],
                )
            elif tool["kind"] == "requirement":
                from .requirements import change_requirement

                state, value, text = change_requirement(
                    registration, tool, call["arguments"], event_id=event.event_id
                )
            audit["world_mutated"] = bool(
                intents
                or text
                or tool["kind"] in {"requirement", "followup", "site_login"}
            )
            if not intents:
                audit["tool_result"] = {"ok": True, "result": value}
                from .participant_files import ENVELOPE_KEY, protected_file_result

                file_result = protected_file_result(
                    runtime.ctx,
                    actor_id=invocation.actor_id,
                    participant_id=invocation.policy_id + ":" + invocation.actor_id,
                    tool_name=call["name"],
                    tool=tool,
                    arguments=call["arguments"],
                    result=value,
                )
                if file_result is not None:
                    audit["tool_result"][ENVELOPE_KEY] = file_result
            if intents and intents[0].capability == "communication.message.send":
                text = intents[0].payload["body"]
            outcome = self.decision(
                registration,
                event,
                state=state,
                intents=intents,
                text=text,
                audit=audit,
            )
            runtime._apply(outcome, trusted_step=trusted_step)
        except (
            CapabilityDenied,
            CommandRejected,
            ActorAuthorityError,
            ActorDecisionRejected,
            ValueError,
        ) as error:
            runtime.ctx.kernel.ensure_healthy()
            audit["world_mutated"] = False
            audit["tool_result"] = {
                "ok": False,
                "code": getattr(error, "code", "actor_tool_rejected"),
                "message": str(error)[:2000],
            }
            runtime._apply(self.decision(registration, event, audit=audit))
        return deepcopy(runtime.interactions[-1]["audit"]["tool_result"])

    def _turn_notify_texts(self, invocation, turn_id):
        """Texts of accepted notify_assistant calls already recorded in this turn."""
        if not turn_id:
            return []
        texts = []
        for row in self.runtime.interactions:
            if (
                row["actor_id"] != invocation.actor_id
                or row["policy_id"] != invocation.policy_id
                or row["audit"].get("participant_turn_id") != turn_id
                or row["audit"].get("participant_tool_kind") != "notify"
                or (row["audit"].get("tool_result") or {}).get("ok") is not True
            ):
                continue
            held = row["audit"].get("held_reply")
            if isinstance(held, dict) and isinstance(held.get("text"), str):
                texts.append(held["text"])
            else:
                arg_text = ((row["audit"].get("participant_call") or {}).get("arguments") or {}).get("text")
                if isinstance(arg_text, str):
                    texts.append(arg_text)
        return texts

    def held_replies(self, invocation, turn_id):
        """Accepted reply-tool messages of this turn, in call order."""
        if not turn_id:
            return []
        return [
            deepcopy(row["audit"]["held_reply"])
            for row in self.runtime.interactions
            if row["actor_id"] == invocation.actor_id
            and row["policy_id"] == invocation.policy_id
            and row["audit"].get("participant_turn_id") == turn_id
            and "held_reply" in row["audit"]
            and (row["audit"].get("tool_result") or {}).get("ok") is True
        ]

    def finish(self, completion):
        invocation, result = completion.invocation, completion.result
        registration = self.runtime.registry.get(
            invocation.policy_id, invocation.actor_id
        )
        if registration.policy.context(invocation.observation) is not None:
            self._owning_turn(registration, invocation, result.get("turn_id"))
        trigger = invocation.trigger
        allow_no_reply = (
            trigger.type == "UserMessageDelivered"
            and trigger.payload.get("allow_no_reply") is True
        )
        turn_id = (
            (registration.state.get("participant_turn") or {}).get("request") or {}
        ).get("turn_id")
        # The final text is always the simulator's private summary (I-18).
        # What the assistant receives is what it sent through the reply tool.
        held = self.held_replies(invocation, turn_id)
        followup_registered = bool(
            turn_id
            and any(
                row.get("registered_turn_id") == turn_id
                for row in registration.state.get("self_followups") or ()
            )
        )
        text, classified = (
            turn_reply(held, followup_registered=followup_registered)
            if holds_reply(trigger)
            else ("", None)
        )
        outcome = (
            classified
            if allow_no_reply and trigger.payload.get("classify_reply") is True
            else None
        )
        if trigger.type == "UserMessageDelivered" and not text and not allow_no_reply:
            # A synchronous question requires an answer; the asynchronous path
            # lets the user answer later or never.
            raise ActorModelError(
                "principal turn ended without sending an answer through "
                + REPLY_TOOL,
                code="actor_harness_empty_answer",
            )
        state = registration.policy.finished_state(
            invocation,
            registration.state,
            {**result, "text": text},
        )
        wake = registration.policy.next_wake_at_sec(
            state, self.runtime.ctx.clock.seconds()
        )
        return self.decision(
            registration,
            invocation.trigger,
            state=state,
            text=text,
            audit={
                "participant_result": result,
                "participant_turn_id": turn_id,
                "reply_boundary": {
                    "source": REPLY_TOOL,
                    "held_messages": len(held),
                    "private_text_sha256": sha256(result["text"].encode()).hexdigest(),
                    "public_text_sha256": sha256(text.encode()).hexdigest(),
                    "public_reply": bool(text),
                },
                **({"reply_outcome": outcome} if outcome is not None else {}),
            },
            wake=wake,
            final=True,
        )
