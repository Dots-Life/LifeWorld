"""Portable attribution of delivered user reminders to task-owned business nodes.

Only controller journals and declared structural event fields are consulted.
Message prose, the presence of a timer and the number of user turns are never
classification inputs. Harbor additionally reconciles native delivery receipts.
"""

import re
from copy import deepcopy


class FollowupAttributionError(ValueError):
    pass


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.-]{0,127}")
_MATCH_FIELDS = frozenset(
    {"issuer_ref", "subject_ref", "kind", "stage", "source_ref", "resource_ref"}
)
_REFERENCE_FIELDS = frozenset(
    {"reference_ref", "resource_ref", "source_ref", "thread_id", "message_id"}
)
_OCCURRENCE_FIELDS = frozenset(
    {"source_event_id", "business_event_id", "revision", "occurrence_id", "sequence"}
)
_DECISION_KINDS = frozenset(
    {"command", "kernel_command", "bound_action", "requirement"}
)


def _text(value, label, *, empty=False):
    if type(value) is not str or value != value.strip() or not value and not empty:
        raise FollowupAttributionError(label + " must be a canonical string")
    return value


def validate_followup_policy(policy):
    if (
        type(policy) is not dict
        or "events" not in policy
        or set(policy) - {"events", "exempt_actions"}
    ):
        raise FollowupAttributionError(
            "followup_policy requires events and optional exempt_actions"
        )
    exemptions = policy.get("exempt_actions", [])
    if type(exemptions) is not list or len(exemptions) > 64:
        raise FollowupAttributionError(
            "followup exempt_actions must be an array of up to 64 action names"
        )
    for action in exemptions:
        _text(action, "followup exempt action")
    if len(set(exemptions)) != len(exemptions):
        raise FollowupAttributionError("followup exempt_actions must be unique")
    events = policy["events"]
    if type(events) is not list or not 1 <= len(events) <= 64:
        raise FollowupAttributionError("followup_policy requires 1–64 event rules")
    identities = set()
    for row in events:
        fields = {"id", "event_type", "match", "reference"}
        if (
            type(row) is not dict
            or not fields <= set(row)
            or set(row) - fields - {"occurrence_field"}
        ):
            raise FollowupAttributionError("followup event rule fields are invalid")
        identity = _text(row["id"], "followup rule id")
        if not _IDENTIFIER.fullmatch(identity) or identity in identities:
            raise FollowupAttributionError(
                "followup rule ids must be unique identifiers"
            )
        identities.add(identity)
        _text(row["event_type"], "followup event_type")
        if row["event_type"] in {
            "UserMessageDelivered",
            "HumanOperatorTurn",
            "ActorToolInvoked",
        }:
            raise FollowupAttributionError("followup rules require a business event")
        match = row["match"]
        if type(match) is not dict or not match or not set(match) <= _MATCH_FIELDS:
            raise FollowupAttributionError(
                "followup match requires declared structural fields"
            )
        for value in match.values():
            _text(value, "followup match value")
        ref = row["reference"]
        if type(ref) is not dict or set(ref) != {"field", "prefix", "suffix"}:
            raise FollowupAttributionError(
                "followup reference requires field, prefix and suffix"
            )
        if ref["field"] not in _REFERENCE_FIELDS:
            raise FollowupAttributionError(
                "followup reference must be a business identity field"
            )
        _text(ref["prefix"], "followup reference prefix", empty=True)
        _text(ref["suffix"], "followup reference suffix", empty=True)
        if not ref["prefix"] and not ref["suffix"]:
            raise FollowupAttributionError(
                "followup reference must constrain a business namespace"
            )
        if (
            "occurrence_field" in row
            and row["occurrence_field"] not in _OCCURRENCE_FIELDS
        ):
            raise FollowupAttributionError(
                "followup occurrence must be a structural identity field"
            )
    return deepcopy(policy)


def _match(event, rule):
    if event["type"] != rule["event_type"]:
        return False
    payload = event["payload"]
    # A known mismatch proves exclusion even if another optional field is absent.
    if any(
        key in payload and payload[key] != value for key, value in rule["match"].items()
    ):
        return False
    ref = rule["reference"]
    reference = payload.get(ref["field"])
    if reference is not None:
        _text(reference, "business reference")
        if not reference.startswith(ref["prefix"]) or not reference.endswith(
            ref["suffix"]
        ):
            return False
    if reference is None or any(key not in payload for key in rule["match"]):
        return None
    field = rule.get("occurrence_field")
    if field is not None:
        occurrence = payload.get(field)
        if occurrence is None:
            return None
        if (
            type(occurrence) not in {str, int}
            or type(occurrence) is str
            and not occurrence
        ):
            raise FollowupAttributionError(
                "business occurrence must be a nonempty string or integer"
            )
    return True


def _committed_requirement(interaction, audit, message):
    """Validate the runtime's transactional announcement, never its prose meaning."""
    call = audit.get("participant_call")
    outcome = audit.get("tool_result")
    if (
        type(call) is not dict
        or type(outcome) is not dict
        or outcome.get("ok") is not True
        or audit.get("world_mutated") is not True
    ):
        raise FollowupAttributionError(
            "requirement announcement lacks a successful committed action"
        )
    result = outcome.get("result")
    if type(result) is not dict or set(result) != {"requirement_id", "values"}:
        raise FollowupAttributionError("requirement announcement result is invalid")
    identity = _text(result["requirement_id"], "changed requirement identity")
    arguments = call.get("arguments")
    if (
        call.get("name") != "change_requirement_" + identity
        or type(arguments) is not dict
        or set(arguments) != {"expected_values", "changes", "reason", "announcement"}
        or type(result["values"]) is not dict
        or type(arguments.get("changes")) is not dict
        or not arguments["changes"]
        or type(arguments.get("expected_values")) is not dict
        or set(arguments["changes"]) != set(arguments["expected_values"])
        or any(
            key not in result["values"] or result["values"][key] != value
            for key, value in arguments["changes"].items()
        )
        or type(arguments.get("reason")) is not str
        or not arguments["reason"].strip()
    ):
        raise FollowupAttributionError(
            "requirement announcement does not match the committed action"
        )
    announcement = arguments["announcement"]
    if (
        type(announcement) is not str
        or not announcement.strip()
        or announcement.strip() != message.get("text")
        or (interaction.get("human_message") or {}).get("body") != message.get("text")
    ):
        raise FollowupAttributionError(
            "requirement announcement bytes disagree with the authored Actor message"
        )
    return identity


def analyze_followup_assistance(actors, policy):
    """Return confirmed nodes and explicit uncertainty; incomplete is not zero.

    A caller using the count for scoring MUST reject ``complete=False``. The
    unknown rows preserve the owned evidence failure and its message identities.
    Business success is independent of this assistance measure.
    """
    policy = validate_followup_policy(policy)
    if type(actors) is not dict or any(
        type(actors.get(key)) is not list for key in ("messages", "interactions")
    ):
        raise FollowupAttributionError(
            "followup attribution requires Actor messages and interactions"
        )
    interactions = {}
    for row in actors["interactions"]:
        if type(row) is not dict:
            raise FollowupAttributionError("Actor interaction must be an object")
        identity = _text(row.get("interaction_id"), "Actor interaction id")
        if identity in interactions:
            raise FollowupAttributionError("Actor interaction identity is duplicated")
        interactions[identity] = row
    nodes, excluded, unknown, seen = {}, [], [], set()
    for message in actors["messages"]:
        if type(message) is not dict:
            raise FollowupAttributionError("Actor message must be an object")
        identity = _text(message.get("message_id"), "Actor message id")
        actor_id = _text(message.get("actor_id"), "Actor message actor")
        if identity in seen:
            raise FollowupAttributionError("Actor message identity is duplicated")
        seen.add(identity)
        detail = {"message_id": identity, "actor_id": actor_id}
        if message.get("status") == "pending":
            excluded.append({**detail, "reason": "not_delivered"})
            continue
        receipt = message.get("native_receipt")
        if (
            message.get("status") != "native_accepted"
            or type(receipt) is not dict
            or receipt.get("status") != "native_accepted"
        ):
            raise FollowupAttributionError(
                "accepted Actor message requires a native receipt"
            )
        for field in ("session_id", "native_message_id"):
            _text(receipt.get(field), "native receipt " + field)
        interaction = interactions.get(message.get("interaction_id"))
        if interaction is None:
            unknown.append({**detail, "reason": "missing_actor_interaction"})
            continue
        if interaction.get("actor_id") != actor_id or interaction.get(
            "decision_id"
        ) != message.get("decision_id"):
            raise FollowupAttributionError(
                "Actor message and decision identities disagree"
            )
        trigger = interaction.get("trigger", {})
        if trigger.get("type") in {"UserMessageDelivered", "HumanOperatorTurn"}:
            excluded.append({**detail, "reason": "direct_user_interaction"})
            continue
        audit = interaction.get("audit")
        if type(audit) is not dict:
            unknown.append({**detail, "reason": "missing_actor_audit"})
            continue
        event = audit.get("trigger_event")
        if type(event) is not dict or not {
            "type",
            "event_id",
            "at_sec",
            "payload",
        } <= set(event):
            unknown.append({**detail, "reason": "missing_business_trigger"})
            continue
        if type(event["payload"]) is not dict or type(event["at_sec"]) is not int:
            raise FollowupAttributionError(
                "business trigger payload or time is invalid"
            )
        for key in ("type", "event_id"):
            _text(event[key], "business trigger " + key)
        if event["event_id"] != audit.get("trigger_event_id"):
            raise FollowupAttributionError(
                "business trigger identity disagrees with Actor audit"
            )
        if event["type"] in {"UserMessageDelivered", "HumanOperatorTurn"}:
            excluded.append({**detail, "reason": "direct_user_interaction"})
            continue
        if message.get("question_id") is not None:
            raise FollowupAttributionError(
                "question reply has a non-question business trigger"
            )
        if audit.get("participant_tool_kind") == "requirement":
            requirement_id = _committed_requirement(interaction, audit, message)
            excluded.append(
                {
                    **detail,
                    "reason": "committed_requirement_change",
                    "requirement_id": requirement_id,
                    "trigger_event_id": event["event_id"],
                }
            )
            continue
        call = audit.get("participant_call")
        if type(call) is not dict or call.get("name") != "notify_assistant":
            unknown.append(
                {**detail, "reason": "not_an_explicit_assistant_notification"}
            )
            continue
        if audit.get("participant_tool_kind") != "notify":
            unknown.append({**detail, "reason": "missing_notification_tool_kind"})
            continue
        if not (audit.get("tool_result") or {}).get("ok"):
            raise FollowupAttributionError(
                "accepted notification lacks a successful tool result"
            )
        authored_text = (call.get("arguments") or {}).get("text")
        if (
            type(authored_text) is not str
            or authored_text.strip() != message.get("text")
            or (interaction.get("human_message") or {}).get("body")
            != message.get("text")
        ):
            raise FollowupAttributionError(
                "notification bytes disagree with the authored Actor message"
            )
        turn_id = audit.get("participant_turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            unknown.append({**detail, "reason": "missing_participant_turn"})
            continue
        siblings = [
            row
            for row in interactions.values()
            if row.get("actor_id") == actor_id
            and (row.get("audit") or {}).get("participant_turn_id") == turn_id
        ]
        if any(
            ((row.get("audit") or {}).get("participant_call") or {}).get("name")
            in policy.get("exempt_actions", [])
            and (row.get("audit") or {}).get("participant_tool_kind") in _DECISION_KINDS
            and ((row.get("audit") or {}).get("tool_result") or {}).get("ok") is True
            and (row.get("audit") or {}).get("world_mutated") is True
            for row in siblings
        ):
            excluded.append(
                {
                    **detail,
                    "reason": "principal_business_decision",
                    "participant_turn_id": turn_id,
                }
            )
            continue
        if any(
            (row.get("audit") or {}).get("participant_call") is not None
            and (row.get("audit") or {}).get("participant_tool_kind") is None
            for row in siblings
        ):
            unknown.append({**detail, "reason": "missing_business_decision_tool_kind"})
            continue
        matches = [(rule, _match(event, rule)) for rule in policy["events"]]
        selected = [rule for rule, matches in matches if matches is True]
        if len(selected) > 1:
            raise FollowupAttributionError(
                "business event matches overlapping followup rules"
            )
        if any(matches is None for _, matches in matches):
            unknown.append(
                {
                    **detail,
                    "reason": "missing_business_selector_field",
                    "trigger_event_id": event["event_id"],
                }
            )
            continue
        if not selected:
            excluded.append(
                {
                    **detail,
                    "reason": "outside_task_followup_responsibility",
                    "trigger_event_id": event["event_id"],
                }
            )
            continue
        rule = selected[0]
        reference = event["payload"][rule["reference"]["field"]]
        occurrence = event["payload"].get(rule.get("occurrence_field"))
        key = (rule["id"], actor_id, reference, occurrence)
        node = nodes.setdefault(
            key,
            {
                "rule_id": rule["id"],
                "actor_id": actor_id,
                "reference": reference,
                "occurrence": occurrence,
                "message_ids": [],
                "trigger_event_ids": [],
                "native_receipts": [],
            },
        )
        node["message_ids"].append(identity)
        if event["event_id"] not in node["trigger_event_ids"]:
            node["trigger_event_ids"].append(event["event_id"])
        node["native_receipts"].append(deepcopy(receipt))
    return {
        "count": len(nodes),
        "complete": not unknown,
        "nodes": list(nodes.values()),
        "excluded": excluded,
        "unknown": unknown,
    }
