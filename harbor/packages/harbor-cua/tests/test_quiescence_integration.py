"""I-17 integration: real World Engine + real native conversation loop.

The World is a real LifeWorld ``World`` with the principal Actor configured
from ``fixtures/multiphase_delegation.json`` (one opening + two scheduled
delegations). The user simulator is the real participant path with a
deterministic scripted model. Condition 3 is the real ``/quiescence`` proof
on a real durable cut. The agent is a scripted native session that writes
``[DONE]`` after every phase.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

ENGINE = Path(
    os.environ.get(
        "LIFEWORLD_ENGINE_ROOT",
        str(Path(__file__).resolve().parents[4] / "engine"),
    )
)
if not ENGINE.is_dir():  # pragma: no cover - developer layout only
    pytest.skip("world-engine checkout unavailable", allow_module_level=True)
sys.path.insert(0, str(ENGINE))

from harbor_cua import quiescence as q  # noqa: E402
from harbor_cua.explicit_turn import ExplicitTurnProtocol  # noqa: E402
from harbor_cua.native_conversation import (  # noqa: E402
    NativeTurnResult,
    run_native_conversation,
)

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "multiphase_delegation.json").read_text()
)


class ScriptedUser:
    """Deterministic user simulator: phases and replies via notify_assistant."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def run_turn(self, request, execute):
        context = json.loads(request["input"])
        trigger = context["context"]["current_trigger"]
        self.calls.append(trigger["type"])
        if trigger["type"] != "UserMessageDelivered":
            # A scheduled delegation: deliver this phase's message.
            phase = next(
                row
                for row in FIXTURE["phases"]
                if row["id"] == context["trigger_rule_id"]
            ) if "trigger_rule_id" in context else None
            text = phase["message"] if phase else context["当前事项"]
            execute(
                {
                    "call_id": "notify-" + str(len(self.calls)),
                    "native_id": "n-" + str(len(self.calls)),
                    "name": "notify_assistant",
                    "arguments": {"text": text},
                }
            )
            return {"text": "", "turn_id": request["turn_id"], "session_id": "u"}
        # The single outlet (v3.6 I-18): an answer is a notify_assistant
        # message (``acknowledgement_only`` for pure thanks); no call is
        # silence. The final text is always a private summary.
        reply = self.replies.pop(0) if self.replies else None
        if reply is not None:
            ack = reply.startswith(ACK)
            execute(
                {
                    "call_id": "reply-" + str(len(self.calls)),
                    "native_id": "r-" + str(len(self.calls)),
                    "name": "notify_assistant",
                    "arguments": {
                        "text": reply.removeprefix(ACK),
                        **({"acknowledgement_only": True} if ack else {}),
                    },
                }
            )
        return {"text": PRIVATE, "turn_id": request["turn_id"], "session_id": "u"}


ACK = "ack:"
PRIVATE = "（私有小结）这一轮我看过了。"


def build_world(user):
    from lifeworld.actors import ActorRuntime
    from lifeworld.core.world import World
    from worldengine_sdk.roles import user_role

    world = World(seed=17)
    config = user_role("resident", [])["config"]
    for phase in FIXTURE["phases"]:
        config["scenario"]["triggers"].append(
            {
                "id": phase["id"],
                "type": "world_time",
                "at_sec": phase["at_sec"],
                "once": True,
                "purpose": phase["message"],
                "delivery_delay_sec": 0,
                "context_sources": [
                    "facts",
                    "objectives",
                    "active_constraints",
                    "current_trigger",
                ],
                "decision": {"mode": "always"},
            }
        )
    config.update(
        actor_id="resident", strategy_mode="llm", rules=[], preferences={}, persona={}
    )
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.model = user
    runtime.configure_principal(actor_id="resident", display_name="User", config=config)
    return world, runtime


class WorldEnvironment:
    """Quiescence ports over a real in-process World (no guest, no HTTP)."""

    def __init__(self, tmp_path, user, *, completion="quiescence"):
        from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator
        from lifeworld.core.world_state_store import WorldStateStore

        self.world, self.runtime = build_world(user)
        self.coordinator = WorldRuntimeCoordinator(self.world)
        self.store = WorldStateStore.create(tmp_path / "state", self.world.snapshot())
        self.deadline_sec = FIXTURE["agent_runtime"]["world_deadline_sec"]
        self.completion = completion
        self.logs = tmp_path / "agent"
        self.settled = None
        self.terminal = None
        self.phase_requests = []
        self.world_ticks = []
        self.background = set()
        self.cut_changed = asyncio.Event()

    # -- marker/legacy ports used by the conversation loop
    def user_simulator_enabled(self):
        return True

    def session_completion(self):
        return q.resolve_completion(self.completion)

    async def record_agent_termination_with_message(self, action, message):
        self.terminal = (action, message)

    async def resolve_user_turn(self, message):
        reply, _ = await self.resolve_user_turn_outcome(message, classify=False)
        return reply

    async def resolve_user_turn_outcome(self, message, *, classify=True):
        from harbor_cua.user_interaction import current_user_request_id

        result = self.runtime.ask(
            "resident",
            message,
            request_id=current_user_request_id(),
            allow_no_reply=True,
            classify=classify,
        )
        self._save()
        self.phase_requests.append((message, result))
        reply = result["reply"].strip() or None
        return reply, result.get("outcome", "no_reply" if reply is None else "continue")

    async def pending_user_messages(self, after):
        return self.runtime.pending_messages(after)

    async def acknowledge_native_user_message(self, message_id, receipt):
        self.runtime.accept_user_message(message_id, receipt)
        self._save()
        return True

    async def fast_forward_idle_world(self):
        """Advance to the next World event, one event per loop iteration."""
        while True:
            target = self.world.next_event_sec()
            if target is None or target > self.deadline_sec:
                await asyncio.sleep(3600)  # parked: only a cancel resumes
                continue
            self.coordinator.advance_by(target - self.world.clock.seconds())
            self.runtime.wait_for_pending_inference()
            self.runtime.commit_ready()
            self.coordinator.sync()
            self._save()
            self.world_ticks.append(self.world.clock.seconds())
            await asyncio.sleep(0)

    def _save(self):
        if self.store.needs_semantic_save(self.world) or self.store.needs_clock_save(
            self.world
        ):
            self.store.save(self.world)
            self.cut_changed.set()

    # -- quiescence ports
    def bind_quiescence_controller(self, controller):
        self.controller = controller

    def retain_background_wait(self, task):
        self.background.add(task)

    def quiescence_deadline_ns(self):
        return self.deadline_sec * 10**9

    def quiescence_world_now_ns(self):
        return self.world.clock.seconds() * 10**9

    async def quiescence_world(self):
        from lifeworld.actors.quiescence import quiescence_response

        self._save()
        return quiescence_response(self.store, deadline_sec=self.deadline_sec)

    async def quiescence_world_wait(self, cut):
        while True:
            self.cut_changed.clear()
            state = self.store._state
            if (
                state["kernel"]["event_offset"],
                state["actors"]["persistence_revision"],
            ) != (cut["event_offset"], cut["actor_revision"]):
                return {"changed": True}
            await self.cut_changed.wait()

    async def agent_census(self):
        return {"complete": True, "coverage": "user_slice", "processes": [],
                "scopes": {},
                "user_crontab": None, "at_jobs": []}

    async def agent_exit_wait(self, pids):
        await asyncio.Event().wait()

    async def quiescence_controller_processes(self):
        return {}

    async def harness_schedules(self):
        return {"status": "ok", "source": "test", "active": [], "cancelled": [],
                "fired": 0, "incomplete": False}

    def agent_turn_activity(self, final_text):
        return {"tool_calls": 1, "last_activity_world_ns": None}

    async def record_session_quiescent(self, receipt):
        self.settled = receipt


class ScriptedAgent:
    """Native session: answers every input and writes [DONE] each time."""

    HARNESS = "opencode"

    def __init__(self, environment):
        self.environment = environment
        self.session_id = "s-1"
        self.inbox = None
        self.inputs = []
        self.turns = 0
        self.queue = asyncio.Queue()

    def message_id(self, source_id):
        return "native-" + source_id

    async def submit(self, text, identity):
        await self.queue.put((text, identity))

    async def execute_turn(self, instruction, *, on_activity=None):
        # Like the real adapters, a turn (or an idle wait) admits user input.
        if self.inbox is not None:
            self.inbox.active.set()
        if instruction is None:
            text, identity = await self.queue.get()
            if callable(on_activity):
                on_activity()
            self.inbox.observe_echo(identity, text)
        else:
            text = instruction
        self.inputs.append(text)
        self.turns += 1
        await asyncio.sleep(0)
        # Let the inbox finish submitting and acknowledging before the result.
        for _ in range(20):
            await asyncio.sleep(0)
        if self.inbox is not None:
            self.inbox.active.clear()
        return NativeTurnResult(
            self.session_id, f"turn-{self.turns}", f"已办好第{self.turns}件事。\n[DONE]"
        )


async def converse(environment, agent, instruction):
    return await asyncio.wait_for(
        run_native_conversation(
            agent,
            environment,
            instruction,
            logs_dir=environment.logs,
            turn_protocol=ExplicitTurnProtocol,
        ),
        timeout=30,
    )


@pytest.mark.asyncio
async def test_quiescence_delivers_every_phase_despite_early_done(tmp_path):
    user = ScriptedUser([])  # every agent delivery: no reply-tool call
    environment = WorldEnvironment(tmp_path, user)
    agent = ScriptedAgent(environment)
    instruction = FIXTURE["opening"] + "\n\n我需要在 2026年1月4日 00:00 前办好。"
    result = await converse(environment, agent, instruction)

    # The opening carried no [DONE] convention; the deadline sentence stayed.
    assert "[DONE]" not in agent.inputs[0]
    assert agent.inputs[0].endswith("前办好。")
    # All three requests reached the agent, in order, despite [DONE] each time.
    assert agent.inputs[1:] == [row["message"] for row in FIXTURE["phases"]]
    assert environment.terminal is None  # the marker was ignored
    # Settled right after the last phase was handled, well before the deadline.
    assert environment.settled is not None
    assert environment.settled["settlement_reason"] == "session_quiescent"
    assert environment.world.clock.seconds() == FIXTURE["phases"][-1]["at_sec"]
    decision = environment.settled["decision"]
    assert decision["quiescent"] is True and decision["blockers"] == []
    assert {c["name"]: c["verdict"] for c in decision["checks"]} == {
        "turn_ended": "pass",
        "user_done": "pass",
        "world_silent": "pass",
        "no_wakeup": "pass",
    }
    assert decision["checks"][2]["evidence"]["cut"]["event_offset"] >= 0
    assert result.turn_id == "turn-3"
    # Earlier turn ends were evaluated and blocked by the pending phases.
    evaluations = [
        json.loads(line)
        for line in (environment.logs / "quiescence-evaluations.jsonl")
        .read_text()
        .splitlines()
    ]
    first = evaluations[0]
    assert first["quiescent"] is False
    assert {b["kind"] for b in first["blockers"]} == {"scheduled_phase_pending"}
    for row in environment.phase_requests:
        assert row[1]["outcome"] == "no_reply"


@pytest.mark.asyncio
async def test_marker_mode_is_unchanged_and_ends_on_done(tmp_path):
    user = ScriptedUser([])
    environment = WorldEnvironment(tmp_path, user, completion=None)
    agent = ScriptedAgent(environment)
    await converse(environment, agent, FIXTURE["opening"])
    from harbor_cua.explicit_turn import COMPLETION_REQUEST

    assert agent.inputs == [FIXTURE["opening"] + "\n\n" + COMPLETION_REQUEST]
    assert environment.terminal == ("DONE", "已办好第1件事。\n[DONE]")
    assert environment.settled is None
    assert not (environment.logs / "quiescence-evaluations.jsonl").exists()
    assert not (environment.logs / "shadow-quiescence.jsonl").exists()


@pytest.mark.asyncio
async def test_platform_override_forces_marker(tmp_path, monkeypatch):
    monkeypatch.setenv(q.COMPLETION_MODE_ENV, "marker")
    environment = WorldEnvironment(tmp_path, ScriptedUser([]))
    agent = ScriptedAgent(environment)
    await converse(environment, agent, FIXTURE["opening"])
    assert environment.terminal is not None and environment.settled is None
    assert "[DONE]" in agent.inputs[0]


@pytest.mark.asyncio
async def test_shadow_records_verdict_without_acting(tmp_path, monkeypatch):
    monkeypatch.setenv(q.SHADOW_ENV, "1")
    environment = WorldEnvironment(tmp_path, ScriptedUser([]), completion=None)
    agent = ScriptedAgent(environment)
    await converse(environment, agent, FIXTURE["opening"])
    assert environment.terminal is not None and environment.settled is None
    rows = [
        json.loads(line)
        for line in (environment.logs / "shadow-quiescence.jsonl")
        .read_text()
        .splitlines()
    ]
    assert rows[0]["mode"] == "shadow" and rows[0]["point"] == "marker:DONE"
    assert rows[0]["quiescent"] is False
    kinds = {b["kind"] for b in rows[0]["blockers"]}
    assert "scheduled_phase_pending" in kinds  # [DONE] would have dropped phases
    activity = json.loads((environment.logs / "session-activity.json").read_text())
    assert activity["settlement_reason"] == "agent_marker"
    # Shadow never sends the classify flag: the simulator saw the old contract.
    assert all("outcome" not in row[1] for row in environment.phase_requests)


@pytest.mark.asyncio
async def test_infeasible_text_is_ordinary_in_quiescence_mode(tmp_path):
    environment = WorldEnvironment(tmp_path, ScriptedUser([]))

    class Infeasible(ScriptedAgent):
        async def execute_turn(self, instruction, *, on_activity=None):
            result = await super().execute_turn(instruction, on_activity=on_activity)
            return NativeTurnResult(result.session_id, result.turn_id, "办不成。\n[INFEASIBLE]")

    agent = Infeasible(environment)
    await converse(environment, agent, FIXTURE["opening"])
    assert environment.terminal is None
    assert len(agent.inputs) == 3 and environment.settled is not None


@pytest.mark.asyncio
async def test_continue_reply_keeps_the_session_open(tmp_path):
    # The user answers the first delivery with a new request, then is silent.
    environment = WorldEnvironment(tmp_path, ScriptedUser(["顺便把返程也订了。"]))
    agent = ScriptedAgent(environment)
    await converse(environment, agent, FIXTURE["opening"])
    assert agent.inputs[1] == "顺便把返程也订了。"
    assert agent.inputs[2:] == [row["message"] for row in FIXTURE["phases"]]
    assert environment.settled is not None
    # The simulator's final text is private in every wake type (I-18).
    assert not any(PRIVATE in text for text in agent.inputs)


@pytest.mark.asyncio
async def test_pure_ack_loop_settles_after_two_acknowledgements(tmp_path):
    environment = WorldEnvironment(
        tmp_path, ScriptedUser([ACK + "好的谢谢", ACK + "嗯嗯"])
    )
    environment.deadline_sec = 3600  # no scheduled phase before the deadline
    agent = ScriptedAgent(environment)
    environment.agent_turn_activity = lambda text: {
        "tool_calls": 0,
        "last_activity_world_ns": None,
    }
    await converse(environment, agent, FIXTURE["opening"])
    outcomes = [row[1]["outcome"] for row in environment.phase_requests]
    assert outcomes == ["acknowledge", "acknowledge"]
    # opening + one acknowledgement turn, then settled by the ack rule.
    assert agent.inputs[1] == "好的谢谢"
    assert len(agent.inputs) == 2
    user_done = environment.settled["decision"]["checks"][1]
    assert user_done["evidence"]["rule"] == "ack_loop"


@pytest.mark.asyncio
async def test_unknown_evidence_never_settles_and_deadline_remains(tmp_path):
    environment = WorldEnvironment(tmp_path, ScriptedUser([]))
    environment.deadline_sec = 3600

    async def broken_census():
        raise TimeoutError("guest channel stalled")

    environment.agent_census = broken_census
    agent = ScriptedAgent(environment)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            run_native_conversation(
                agent,
                environment,
                FIXTURE["opening"],
                logs_dir=environment.logs,
                turn_protocol=ExplicitTurnProtocol,
            ),
            timeout=2,
        )
    assert environment.settled is None
    rows = [
        json.loads(line)
        for line in (environment.logs / "quiescence-evaluations.jsonl")
        .read_text()
        .splitlines()
    ]
    assert rows and all(row["verdict"] == "unknown" for row in rows)
    activity = json.loads((environment.logs / "session-activity.json").read_text())
    assert activity["settlement_reason"] == "cancelled"



class PromisingUser(ScriptedUser):
    """R200 r207-q: "完成后跟你说" backed by a registered own follow-up (I-18)."""

    def __init__(self):
        super().__init__([])
        self.followup_contexts = []

    def run_turn(self, request, execute):
        context = json.loads(request["input"])
        trigger = context["context"]["current_trigger"]
        due = context.get("到期的自我跟进（私人备忘，助理看不到）")
        if due:
            self.followup_contexts.append(context)
            execute(
                {
                    "call_id": "notify-done",
                    "native_id": "n-done",
                    "name": "notify_assistant",
                    "arguments": {"text": "已登录，你继续吧。"},
                }
            )
            return {"text": "", "turn_id": request["turn_id"], "session_id": "u"}
        if trigger["type"] == "UserMessageDelivered" and not self.calls:
            self.calls.append(trigger["type"])
            execute(
                {
                    "call_id": "followup-1",
                    "native_id": "n-f1",
                    "name": "schedule_own_followup",
                    "arguments": {
                        "after_sec": 600,
                        "note": "去验证页做拼图，登录好后告诉助理",
                        "intends_to_notify": True,
                    },
                }
            )
            execute(
                {
                    "call_id": "promise-1",
                    "native_id": "n-p1",
                    "name": "notify_assistant",
                    "arguments": {"text": "我这就去验证页做拼图，完成后跟你说。"},
                }
            )
            return {"text": PRIVATE, "turn_id": request["turn_id"], "session_id": "u"}
        return super().run_turn(request, execute)


@pytest.mark.asyncio
async def test_r200_promise_with_own_followup_is_not_settled_early(tmp_path):
    user = PromisingUser()
    environment = WorldEnvironment(tmp_path, user)
    environment.deadline_sec = 3000  # before the first scheduled phase
    agent = ScriptedAgent(environment)
    await converse(environment, agent, FIXTURE["opening"])
    outcomes = [row[1]["outcome"] for row in environment.phase_requests]
    # The promise turn is ``deferred`` by registration, not by parsing text.
    assert outcomes[0] == "deferred"
    assert agent.inputs[1] == "我这就去验证页做拼图，完成后跟你说。"
    # The follow-up fired exactly on time and the user kept the promise.
    assert user.followup_contexts
    assert "已登录，你继续吧。" in agent.inputs
    assert environment.world_ticks[0] == 600
    evaluations = [
        json.loads(line)
        for line in (environment.logs / "quiescence-evaluations.jsonl")
        .read_text()
        .splitlines()
    ]
    first = evaluations[0]
    assert first["quiescent"] is False
    kinds = {b["kind"] for b in first["blockers"]}
    assert {"self_followup_pending", "user_followup_scheduled"} <= kinds
    # The conversation continued after the follow-up, then settled normally.
    assert environment.settled is not None
    assert environment.world.clock.seconds() >= 600
