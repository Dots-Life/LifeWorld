"""Validate a complete Actor owner cut before publishing any restored state."""

from copy import deepcopy

from .dialogue import validate_receipts
from .messages import validate_outbox
from .questions import validate_questions
from .protocol import ActorEventView, _json_object


def restore_actor_runtime(runtime, state):
    with runtime._runtime_lock:
        if runtime._inflight or runtime._ready:
            raise RuntimeError("cannot restore Actor state during active inference")
        state = _json_object(state, "Actor snapshot")
        fields = {
            "host",
            "dialogue_receipts",
            "interaction_sequence",
            "audit_sequence",
            "message_sequence",
            "persistence_revision",
            "consumer_ids",
            "event_queues",
            "corrections",
            "deferred",
            "interactions",
            "message_outbox",
            "questions",
            "constraint_revisions",
            "failures",
            "failure_count",
            "model_service_failure_count",
        }
        # "tool_holds" (v3.6 I-21) is optional: older snapshots have none.
        present = set(state) - {"tool_holds"}
        if present != fields and present != fields - {"questions"}:
            raise ValueError("Actor snapshot fields do not match the current contract")
        holds = state.get("tool_holds", {})
        if not isinstance(holds, dict) or any(
            not isinstance(key, str)
            or not key
            or type(value) is not int
            or value < 0
            for key, value in holds.items()
        ):
            raise ValueError("Actor snapshot tool_holds are invalid")
        state = {**state, "questions": state.get("questions", {})}
        for key in (
            "interaction_sequence",
            "audit_sequence",
            "message_sequence",
            "persistence_revision",
            "failure_count",
            "model_service_failure_count",
        ):
            if type(state[key]) is not int or state[key] < 0:
                raise ValueError(f"Actor {key} must be a nonnegative integer")
        host = runtime.host.validate_snapshot(state["host"])
        from .requirements import validate_restored_requirements

        for registration in runtime.registry.registrations():
            key = "|".join(registration.key)
            validate_restored_requirements(registration.state, host[key]["state"])
        receipts = validate_receipts(state["dialogue_receipts"])
        if state["interaction_sequence"] < len(receipts):
            raise ValueError("Actor dialogue counter is behind its receipts")
        consumers = {
            f"{policy}|{actor}": value
            for (policy, actor), value in runtime._consumer_ids.items()
        }
        if state["consumer_ids"] != consumers:
            raise ValueError(
                "Actor consumers must match the registered projection routes"
            )
        raw_queues = state["event_queues"]
        if not isinstance(raw_queues, dict) or set(raw_queues) - set(consumers):
            raise ValueError("Actor event queues contain unregistered actors")
        queues = {}
        event_fields = {
            "type",
            "payload",
            "at_sec",
            "datetime",
            "event_id",
            "causal_chain_id",
        }
        for identity, rows in raw_queues.items():
            if not isinstance(rows, list):
                raise ValueError("Actor event queue must be a list")
            events = []
            for row in rows:
                if not isinstance(row, dict) or set(row) != event_fields:
                    raise ValueError(
                        "Actor queued event fields do not match the current contract"
                    )
                event = ActorEventView(**row)
                if event.type == "ActorPolicyTimer" and (
                    event.payload.get("scheduled_for")
                    != host[identity]["pending_timer_for_sec"]
                ):
                    raise ValueError(
                        "Actor queued timer differs from its pending timer"
                    )
                events.append(event)
            queues[tuple(identity.split("|"))] = events
        from .deferred import validate
        from .correction import validate as validate_corrections

        corrections = validate_corrections(state["corrections"], queues)

        deferred = validate(runtime, state["deferred"], host, queues)
        for key in ("interactions", "constraint_revisions", "failures"):
            if not isinstance(state[key], list) or any(
                not isinstance(row, dict) for row in state[key]
            ):
                raise ValueError(f"Actor {key} must contain objects")
        interactions = state["interactions"]
        if len(interactions) != state["audit_sequence"]:
            raise ValueError("Actor audit counter differs from its interaction journal")
        decisions = set()
        interaction_fields = {
            "interaction_id",
            "decision_id",
            "policy_id",
            "actor_id",
            "trigger",
            "selected_outcome",
            "claimed_effect",
            "domain_intents",
            "human_message",
            "kernel_result",
            "audit",
        }
        for index, row in enumerate(interactions):
            if (
                set(row) != interaction_fields
                or row.get("interaction_id") != f"actor-interaction-{index}"
                or f"{row.get('policy_id')}|{row.get('actor_id')}" not in host
                or not isinstance(row.get("decision_id"), str)
                or not row["decision_id"]
                or row["decision_id"] in decisions
                or not isinstance(row.get("human_message"), dict)
                or not isinstance(row.get("trigger"), dict)
            ):
                raise ValueError("Actor interaction journal identity is inconsistent")
            message, trigger = row["human_message"], row["trigger"]
            if (
                set(message) != {"body", "subject"}
                or any(not isinstance(value, str) for value in message.values())
                or set(trigger) != {"type", "event_id", "at_sec"}
                or type(trigger["at_sec"]) is not int
                or trigger["at_sec"] < 0
            ):
                raise ValueError("Actor interaction message or trigger is malformed")
            decisions.add(row["decision_id"])
        principals = {
            item.actor.actor_id
            for item in runtime.registry.registrations()
            if item.actor.kind == "principal"
        }
        outbox = validate_outbox(
            state["message_outbox"],
            sequence=state["message_sequence"],
            interactions=interactions,
            principal_ids=principals,
        )
        questions = validate_questions(state["questions"])
        outbox_by_question = {}
        for row in outbox:
            question_id = row["question_id"]
            if question_id is None:
                continue
            question = questions.get(question_id)
            if (
                question is None
                or question_id in outbox_by_question
                or question["state"]
                != ("EXPIRED" if row["status"] == "expired" else "ANSWERED")
                # tool_delivered rows belong to an answered question (I-21).
                or question["reply_due_at_sec"] != row["deliver_after_sec"]
            ):
                raise ValueError("outbox delivery contradicts its question lifecycle")
            outbox_by_question[question_id] = row
        for question_id, question in questions.items():
            if question["state"] != "ANSWERED":
                continue
            receipt = receipts.get(question_id)
            message = outbox_by_question.get(question_id)
            if (
                receipt is None
                or message is None
                or receipt["response"]["reply"] != question["reply_text"]
                or message["text"] != question["reply_text"]
                or message["message_id"] != question["message_id"]
            ):
                raise ValueError("Answered Actor question has no matching delivery")
        by_interaction = {row["interaction_id"]: row for row in interactions}
        by_event = {row["trigger"]["event_id"]: row for row in interactions}
        for registration in host.values():
            for requirement in (
                registration["state"].get("effective_requirements", {}).values()
            ):
                for change in requirement["changes"]:
                    interaction = by_event.get(change["event_id"])
                    if (
                        interaction is None
                        or interaction["actor_id"] != change["actor_id"]
                        or interaction["human_message"]["body"]
                        != change["announcement"].strip()
                        or not interaction["audit"].get("world_mutated")
                    ):
                        raise ValueError(
                            "requirement revision has no committed announcement and tool receipt"
                        )
        for row in state["constraint_revisions"]:
            interaction = by_interaction.get(row.get("interaction_id"))
            if interaction is None or any(
                row.get(field) != interaction[field]
                for field in ("actor_id", "decision_id")
            ):
                raise ValueError(
                    "Actor constraint revision has no matching interaction"
                )
        model_count = state["model_service_failure_count"]
        retained_model = sum(
            row.get("status") == "MODEL_SERVICE_FAULTED"
            and row.get("owner") == "model_service"
            for row in state["failures"]
        )
        if (
            model_count > state["failure_count"]
            or model_count < retained_model
            or state["failure_count"] - model_count
            < len(state["failures"]) - retained_model
        ):
            raise ValueError(
                "Actor model failure counter disagrees with retained failures"
            )
        if state["failure_count"] < len(state["failures"]):
            raise ValueError("Actor failure counter is behind its retained journal")

        # All validation precedes publication, including registry state. Pending
        # inference remains as its durable queue head and is recomputed on resume.
        runtime.host.restore(host)
        runtime._interaction_sequence = state["interaction_sequence"]
        runtime._audit_sequence = state["audit_sequence"]
        runtime._message_sequence = state["message_sequence"]
        runtime._persistence_revision = state["persistence_revision"]
        runtime.dialogue_receipts = deepcopy(receipts)
        runtime._event_queues = queues
        runtime._corrections = corrections
        runtime._deferred = deferred
        runtime.interactions = interactions
        runtime.message_outbox = outbox
        runtime.questions = questions
        if any(question_id not in questions for question_id in holds):
            raise ValueError("Actor snapshot tool_holds name unknown questions")
        # A restored World has no native tool waiting: every hold is released,
        # so a held answer becomes an ordinary user message (v3.6 I-21).
        runtime._tool_held_questions = set()
        runtime.constraint_revisions = state["constraint_revisions"]
        runtime.failures = state["failures"][:20]
        runtime._recent_failures = state["failures"][20:]
        runtime._failure_count = state["failure_count"]
        runtime._model_service_failure_count = state["model_service_failure_count"]
