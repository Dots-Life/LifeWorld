"""Transactional same-store commit for Actor decisions and journals."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


def commit_actor_store_batch(
    runtime: Any,
    *,
    registration: Any,
    outcome: Any,
    decision_id: str,
    intents: tuple[Any, ...],
    kernel_result: Any,
    commit_seq: int,
    dialogue_request: Any = None,
) -> None:
    """Commit one Actor state/journal batch or restore the complete prior batch."""

    decision = outcome.decision
    with runtime._runtime_lock:
        registration_snapshot = (
            deepcopy(registration.state),
            registration.wake_at_sec,
            registration.pending_timer_for_sec,
            registration.timer_retry_not_before_sec,
            registration.state_version,
        )
        interactions_snapshot = deepcopy(runtime.interactions)
        revisions_snapshot = deepcopy(runtime.constraint_revisions)
        messages_snapshot = deepcopy(runtime.message_outbox)
        questions_snapshot = deepcopy(runtime.questions)
        dialogue_snapshot = dict(runtime.dialogue_receipts)
        audit_sequence_snapshot = runtime._audit_sequence
        message_sequence_snapshot = runtime._message_sequence
        persistence_snapshot = runtime._persistence_revision

        try:
            interaction_id = f"actor-interaction-{runtime._audit_sequence}"
            audit = deepcopy(decision.audit)
            # This key is reserved for controller admission, never a model
            # claim. It records only the actual user-facing speech act.
            audit.pop("user_dialogue_request", None)
            if dialogue_request is not None:
                if dialogue_request.actor_id != outcome.actor_id:
                    raise ValueError("dialogue request belongs to another Actor")
                audit["user_dialogue_request"] = {
                    "request_id": dialogue_request.request_id,
                    "actor_id": dialogue_request.actor_id,
                    "text": dialogue_request.message,
                    "digest": dialogue_request.digest,
                    "event_id": dialogue_request.event_id,
                    "asked_at_sec": outcome.trigger.at_sec,
                    "committed_at_sec": runtime.ctx.clock.seconds(),
                    "channel": "native_async" if dialogue_request.deliver_via_outbox else "sync_response",
                }
            if "participant_call" in audit and "tool_result" not in audit:
                audit["tool_result"] = {
                    "ok": kernel_result.ok,
                    "result": deepcopy(kernel_result.result),
                    "commit_seq": commit_seq,
                }
            interaction = {
                "interaction_id": interaction_id,
                "decision_id": decision_id,
                "policy_id": outcome.policy_id,
                "actor_id": outcome.actor_id,
                "trigger": {
                    "type": outcome.trigger.type,
                    "event_id": outcome.trigger.event_id,
                    "at_sec": outcome.trigger.at_sec,
                },
                "selected_outcome": decision.selected_outcome,
                "claimed_effect": decision.claimed_effect.as_dict(),
                "domain_intents": [
                    {
                        "intent_id": intent.intent_id,
                        "capability": intent.capability,
                        "resource_ref": intent.resource_ref,
                    }
                    for intent in intents
                ],
                "human_message": decision.human_message.as_dict(),
                "kernel_result": (
                    kernel_result.as_dict() if kernel_result is not None else None
                ),
                "audit": audit,
            }
            revision_rows = [
                {
                    **revision.as_dict(),
                    "interaction_id": interaction_id,
                    "decision_id": decision_id,
                    "actor_id": outcome.actor_id,
                    "at_sec": outcome.trigger.at_sec,
                }
                for revision in decision.constraint_revisions
            ]
            next_questions = deepcopy(runtime.questions)
            question = (
                next_questions.get(dialogue_request.request_id)
                if dialogue_request is not None
                and dialogue_request.deliver_via_outbox
                else None
            )
            async_question_reply = bool(
                question is not None
                and question["state"] in {"PENDING", "EXPIRED"}
                and question["actor_id"] == outcome.actor_id
                and question["reply_text"] is None
            )
            question_expired = bool(
                async_question_reply
                and question["expires_at_sec"] is not None
                and question["expires_at_sec"] <= runtime.ctx.clock.seconds()
            )
            # v3.6 I-21: the window only decides whether the answer can still
            # be the tool result; a later reply is still the user's message.
            live_question_reply = async_question_reply
            from .scenario import scenario_event_trigger

            trigger_config = (
                scenario_event_trigger(
                    registration.state,
                    trigger_type="incoming_message",
                    event_type="UserMessageDelivered",
                )
                if async_question_reply
                else None
            )
            delivery_delay_sec = (
                int(trigger_config.get("delivery_delay_sec", 0))
                if trigger_config is not None
                else 0
            )
            message_row = None
            if (
                registration.actor.kind == "principal"
                # Direct questions return their reply through the caller. Other
                # triggers deliver the user's message independently of whether
                # the decision also performed an authorized business action.
                and (
                    outcome.trigger.type
                    not in {"UserMessageDelivered", "HumanOperatorTurn"}
                    or live_question_reply
                )
                and decision.human_message.body
            ):
                message_row = {
                    "sequence": runtime._message_sequence + 1,
                    "message_id": f"actor-message-{runtime._message_sequence}",
                    "interaction_id": interaction_id,
                    "decision_id": decision_id,
                    "actor_id": outcome.actor_id,
                    "text": decision.human_message.body,
                    "subject": decision.human_message.subject,
                    "authored_world_sec": outcome.trigger.at_sec,
                    "committed_world_sec": runtime.ctx.clock.seconds(),
                    "status": "pending",
                    "native_receipt": None,
                    "accepted_world_sec": None,
                    "question_id": (
                        dialogue_request.request_id
                        if live_question_reply
                        else None
                    ),
                    "deliver_after_sec": (
                        question["asked_at_sec"] + delivery_delay_sec
                        if live_question_reply
                        else runtime.ctx.clock.seconds()
                    ),
                }

            next_interactions = [*runtime.interactions, interaction]
            next_revisions = [
                *runtime.constraint_revisions,
                *revision_rows,
            ]
            next_messages = list(runtime.message_outbox)
            if message_row is not None:
                next_messages.append(message_row)

            next_dialogues = dict(runtime.dialogue_receipts)
            if dialogue_request is not None:
                if (
                    outcome.trigger.type
                    not in {"UserMessageDelivered", "HumanOperatorTurn"}
                    or outcome.trigger.event_id != dialogue_request.event_id
                ):
                    raise ValueError(
                        "dialogue receipt does not belong to this Actor decision"
                    )
                if dialogue_request.request_id in next_dialogues:
                    raise ValueError("dialogue request was already committed")
                receipt_response = {
                    "reply": decision.human_message.body,
                    "asked_count": len(decision.next_state["asks"]),
                }
                if dialogue_request.classify:
                    reply_outcome = decision.audit.get("reply_outcome")
                    if reply_outcome is None:
                        reply_outcome = (
                            "continue" if decision.human_message.body else "no_reply"
                        )
                    if reply_outcome not in {
                        "continue",
                        "acknowledge",
                        "no_reply",
                        "deferred",
                    } or (
                        # ``deferred`` may carry words or be silent.
                        reply_outcome != "deferred"
                        and (reply_outcome == "no_reply")
                        == bool(decision.human_message.body)
                    ):
                        raise ValueError("simulator reply outcome contradicts its text")
                    receipt_response["outcome"] = reply_outcome
                next_dialogues[dialogue_request.request_id] = {
                    "digest": dialogue_request.digest,
                    "response": receipt_response,
                }
                if (
                    async_question_reply
                    and dialogue_request.request_id in next_questions
                ):
                    row = next_questions[dialogue_request.request_id]
                    row["answered_at_sec"] = runtime.ctx.clock.seconds()
                    row["reply_due_at_sec"] = row["asked_at_sec"] + delivery_delay_sec
                    if message_row is None:
                        row["state"] = "EXPIRED" if question_expired else "IGNORED"
                    else:
                        row["state"] = "ANSWERED"
                        row["reply_text"] = decision.human_message.body
                        row["message_id"] = message_row["message_id"]
            from dataclasses import replace

            next_state = deepcopy(decision.next_state)
            for requirement in next_state.get("effective_requirements", {}).values():
                for change in requirement["changes"]:
                    if change["commit_seq"] is None:
                        if change["event_id"] != outcome.trigger.event_id:
                            raise ValueError(
                                "requirement change belongs to another transaction"
                            )
                        change["commit_seq"] = commit_seq
                        change["committed_at_sec"] = runtime.ctx.clock.seconds()
            outcome = replace(
                outcome, decision=replace(decision, next_state=next_state)
            )
            runtime.host.commit(outcome)
            for row in revision_rows:
                row["committed_at_sec"] = runtime.ctx.clock.seconds()
                row["event_store_position"] = commit_seq
            runtime.dialogue_receipts = next_dialogues
            runtime.interactions = next_interactions
            runtime.constraint_revisions = next_revisions
            runtime.message_outbox = next_messages
            runtime.questions = next_questions
            runtime._audit_sequence += 1
            if message_row is not None:
                runtime._message_sequence += 1
            runtime._persistence_revision += 1
        except Exception:
            (
                registration.state,
                registration.wake_at_sec,
                registration.pending_timer_for_sec,
                registration.timer_retry_not_before_sec,
                registration.state_version,
            ) = registration_snapshot
            runtime.interactions = interactions_snapshot
            runtime.constraint_revisions = revisions_snapshot
            runtime.message_outbox = messages_snapshot
            runtime.questions = questions_snapshot
            runtime.dialogue_receipts = dialogue_snapshot
            runtime._audit_sequence = audit_sequence_snapshot
            runtime._message_sequence = message_sequence_snapshot
            runtime._persistence_revision = persistence_snapshot
            raise
