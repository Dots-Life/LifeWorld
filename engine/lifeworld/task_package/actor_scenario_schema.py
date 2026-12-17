"""Task-owned, runtime-enforced scenario contract for user and NPC actors."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from ..apps.package_schema import AppPackageError


ACTOR_SCENARIO_SCHEMA_ID = "lifeworld.actor-scenario"

CONTEXT_SOURCES = frozenset(
    {
        "persona",
        "role",
        "facts",
        "active_constraints",
        "objectives",
        "visible_observations",
        "organization_private",
        "organization_public",
        "current_trigger",
    }
)

NEGOTIATION_CAPABILITIES = frozenset({"persuasion", "bargaining", "deception"})
NEGOTIATION_MODES = frozenset({"disabled", "bounded", "scripted"})
TRIGGER_TYPES = frozenset({"world_time", "world_event", "incoming_message"})
TRIGGER_DECISION_MODES = frozenset({"always", "llm_guarded"})
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.-]{0,127}")


def _error(message: str) -> AppPackageError:
    return AppPackageError(f"invalid actor scenario: {message}")


def _exact(value: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _error(f"unknown {label} fields: {unknown}")


def _required(value: dict[str, Any], required: set[str], label: str) -> None:
    missing = sorted(required - set(value))
    if missing:
        raise _error(f"missing {label} fields: {missing}")


def _text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise _error(f"{label} must be a string")
    if value != value.strip():
        raise _error(f"{label} must not contain surrounding whitespace")
    if not allow_empty and not value:
        raise _error(f"{label} cannot be empty")
    return value


def _identifier(value: Any, label: str) -> str:
    result = _text(value, label)
    if not _IDENTIFIER.fullmatch(result):
        raise _error(f"{label} must be a stable lower-case identifier")
    return result


def _boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise _error(f"{label} must be a boolean")
    return value


def _strings(
    value: Any, label: str, *, allowed: frozenset[str] | None = None
) -> list[str]:
    if not isinstance(value, list):
        raise _error(f"{label} must be a list")
    result = [_text(item, f"{label}[{index}]") for index, item in enumerate(value)]
    if len(result) != len(set(result)):
        raise _error(f"{label} cannot contain duplicates")
    if allowed is not None:
        unknown = sorted(set(result) - allowed)
        if unknown:
            raise _error(f"{label} contains unsupported values: {unknown}")
    return result


def _validate_negotiation(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _error("dialogue_policy.negotiation must be an object")
    _exact(value, set(NEGOTIATION_CAPABILITIES), "negotiation")
    _required(value, set(NEGOTIATION_CAPABILITIES), "negotiation")
    result: dict[str, Any] = {}
    for capability in sorted(NEGOTIATION_CAPABILITIES):
        row = value[capability]
        if not isinstance(row, dict):
            raise _error(f"negotiation.{capability} must be an object")
        _exact(
            row,
            {"mode", "rules", "allowed_outcomes", "consequences"},
            f"negotiation.{capability}",
        )
        _required(row, {"mode"}, f"negotiation.{capability}")
        mode = _text(row["mode"], f"negotiation.{capability}.mode")
        if mode not in NEGOTIATION_MODES:
            raise _error(f"negotiation.{capability}.mode is unsupported")
        rules = _strings(
            row["rules"] if "rules" in row else [],
            f"negotiation.{capability}.rules",
        )
        outcomes = _strings(
            row["allowed_outcomes"] if "allowed_outcomes" in row else [],
            f"negotiation.{capability}.allowed_outcomes",
        )
        consequences = _strings(
            row["consequences"] if "consequences" in row else [],
            f"negotiation.{capability}.consequences",
        )
        if mode != "disabled" and not rules:
            raise _error(f"negotiation.{capability} requires bounded rules")
        if mode == "disabled" and (outcomes or consequences):
            raise _error(
                f"negotiation.{capability} cannot declare outcomes while disabled"
            )
        result[capability] = {
            "mode": mode,
            "rules": rules,
            "allowed_outcomes": outcomes,
            "consequences": consequences,
        }
    return result


def validate_actor_scenario(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _error("scenario must be an object")
    _exact(
        value,
        {
            "schema_id",
            "scenario_id",
            "restriction_prompt",
            "context",
            "dialogue_policy",
            "triggers",
            "business_actions",
            "package_observations",
        },
        "scenario",
    )
    _required(
        value,
        {
            "schema_id",
            "scenario_id",
            "restriction_prompt",
            "context",
            "dialogue_policy",
            "triggers",
        },
        "scenario",
    )
    if value["schema_id"] != ACTOR_SCENARIO_SCHEMA_ID:
        raise _error(f"schema_id must be {ACTOR_SCENARIO_SCHEMA_ID!r}")
    scenario_id = _identifier(value["scenario_id"], "scenario_id")
    restriction = _text(value["restriction_prompt"], "restriction_prompt")

    context = value["context"]
    if not isinstance(context, dict):
        raise _error("context must be an object")
    _exact(context, {"sources", "required_sources"}, "context")
    _required(context, {"sources", "required_sources"}, "context")
    sources = _strings(context["sources"], "context.sources", allowed=CONTEXT_SOURCES)
    required_sources = _strings(
        context["required_sources"], "context.required_sources", allowed=CONTEXT_SOURCES
    )
    if not set(required_sources) <= set(sources):
        raise _error("required context knowledge must be explicitly authorized")
    dialogue = value["dialogue_policy"]
    if not isinstance(dialogue, dict):
        raise _error("dialogue_policy must be an object")
    _exact(
        dialogue,
        {
            "strategy",
            "max_turns",
            "on_repeated_pressure",
            "negotiation",
        },
        "dialogue_policy",
    )
    _required(
        dialogue,
        {"strategy", "max_turns", "on_repeated_pressure", "negotiation"},
        "dialogue_policy",
    )
    strategy = _text(dialogue["strategy"], "dialogue_policy.strategy")
    repeated = _text(
        dialogue["on_repeated_pressure"],
        "dialogue_policy.on_repeated_pressure",
    )
    max_turns = dialogue["max_turns"]
    if (
        not isinstance(max_turns, int)
        or isinstance(max_turns, bool)
        or not 1 <= max_turns <= 200
    ):
        raise _error("dialogue_policy.max_turns must be an integer in [1, 200]")

    triggers = value["triggers"]
    if not isinstance(triggers, list):
        raise _error("triggers must be a list")
    trigger_ids: set[str] = set()
    event_trigger_keys: set[tuple[str, str]] = set()
    canonical_triggers: list[dict[str, Any]] = []
    for index, trigger in enumerate(triggers):
        if not isinstance(trigger, dict):
            raise _error(f"triggers[{index}] must be an object")
        _exact(
            trigger,
            {
                "id",
                "type",
                "at_sec",
                "event_type",
                "once",
                "purpose",
                "recipient_ref",
                "thread_id",
                "subject",
                "channel",
                "delivery_delay_sec",
                "reply_probability",
                "expires_after_sec",
                "context_sources",
                "decision",
            },
            f"triggers[{index}]",
        )
        _required(
            trigger,
            {
                "id",
                "type",
                "once",
                "purpose",
                "delivery_delay_sec",
                "context_sources",
                "decision",
            },
            f"triggers[{index}]",
        )
        trigger_id = _identifier(trigger["id"], f"triggers[{index}].id")
        if trigger_id in trigger_ids:
            raise _error(f"duplicate trigger id {trigger_id!r}")
        trigger_ids.add(trigger_id)
        trigger_type = _text(trigger["type"], f"trigger {trigger_id!r}.type")
        if trigger_type not in TRIGGER_TYPES:
            raise _error(f"trigger {trigger_id!r}.type is unsupported")
        at_sec = trigger["at_sec"] if "at_sec" in trigger else None
        event_type = (
            _text(
                trigger["event_type"],
                f"trigger {trigger_id!r}.event_type",
            )
            if "event_type" in trigger
            else None
        )
        if trigger_type == "world_time":
            if not isinstance(at_sec, int) or isinstance(at_sec, bool) or at_sec < 0:
                raise _error(f"trigger {trigger_id!r} requires non-negative at_sec")
            if event_type is not None:
                raise _error(f"world-time trigger {trigger_id!r} cannot set event_type")
        else:
            if event_type is None:
                raise _error(f"trigger {trigger_id!r} requires event_type")
            if at_sec is not None:
                raise _error(f"event trigger {trigger_id!r} cannot set at_sec")
            event_key = (trigger_type, event_type)
            if event_key in event_trigger_keys:
                raise _error(
                    f"duplicate {trigger_type} trigger for event {event_type!r}"
                )
            event_trigger_keys.add(event_key)
        context_sources = _strings(
            trigger["context_sources"],
            f"trigger {trigger_id!r}.context_sources",
            allowed=CONTEXT_SOURCES,
        )
        if not set(context_sources) <= set(sources):
            raise _error(f"trigger {trigger_id!r} requests undeclared context")
        if not set(required_sources) <= set(context_sources):
            raise _error(f"trigger {trigger_id!r} omits required role knowledge")
        decision = trigger["decision"]
        if not isinstance(decision, dict):
            raise _error(f"trigger {trigger_id!r}.decision must be an object")
        _exact(decision, {"mode", "prompt"}, f"trigger {trigger_id!r}.decision")
        _required(decision, {"mode"}, f"trigger {trigger_id!r}.decision")
        mode = _text(
            decision["mode"],
            f"trigger {trigger_id!r}.decision.mode",
        )
        prompt = (
            _text(
                decision["prompt"],
                f"trigger {trigger_id!r}.decision.prompt",
            )
            if "prompt" in decision
            else None
        )
        if mode not in TRIGGER_DECISION_MODES:
            raise _error(f"trigger {trigger_id!r}.decision.mode is unsupported")
        if mode == "llm_guarded" and prompt is None:
            raise _error(f"trigger {trigger_id!r} requires a decision prompt")
        if mode == "always" and prompt is not None:
            raise _error(
                f"always trigger {trigger_id!r} cannot declare a decision prompt"
            )
        delay = trigger["delivery_delay_sec"]
        if (
            not isinstance(delay, int)
            or isinstance(delay, bool)
            or delay < 0
            or delay > 86400
        ):
            raise _error(f"trigger {trigger_id!r}.delivery_delay_sec is invalid")
        reply_probability = trigger.get("reply_probability")
        if reply_probability is not None and (
            isinstance(reply_probability, bool)
            or not isinstance(reply_probability, (int, float))
            or not 0 <= reply_probability <= 1
        ):
            raise _error(f"trigger {trigger_id!r}.reply_probability is invalid")
        expires_after_sec = trigger.get("expires_after_sec")
        if expires_after_sec is not None and (
            not isinstance(expires_after_sec, int)
            or isinstance(expires_after_sec, bool)
            or not 1 <= expires_after_sec <= 86400
        ):
            raise _error(f"trigger {trigger_id!r}.expires_after_sec is invalid")
        canonical_triggers.append(
            {
                **deepcopy(trigger),
                "id": trigger_id,
                "type": trigger_type,
                "once": _boolean(trigger["once"], f"trigger {trigger_id!r}.once"),
                "purpose": _text(
                    trigger["purpose"],
                    f"trigger {trigger_id!r}.purpose",
                ),
                "context_sources": context_sources,
                "decision": (
                    {"mode": mode, "prompt": prompt}
                    if prompt is not None
                    else {"mode": mode}
                ),
                "delivery_delay_sec": delay,
                **(
                    {"reply_probability": float(reply_probability)}
                    if reply_probability is not None
                    else {}
                ),
                **(
                    {"expires_after_sec": expires_after_sec}
                    if expires_after_sec is not None
                    else {}
                ),
            }
        )

    from ..actors.business_actions import validate_business_actions

    from ..actors.observation_schema import validate_observation_declarations

    actions = validate_business_actions(value.get("business_actions", []))
    observations = validate_observation_declarations(
        value.get("package_observations", [])
    )
    return {
        "business_actions": actions,
        "package_observations": deepcopy(observations),
        "schema_id": ACTOR_SCENARIO_SCHEMA_ID,
        "scenario_id": scenario_id,
        "restriction_prompt": restriction,
        "context": {
            "sources": sources,
            "required_sources": required_sources,
        },
        "dialogue_policy": {
            "strategy": strategy,
            "max_turns": max_turns,
            "on_repeated_pressure": repeated,
            "negotiation": _validate_negotiation(dialogue["negotiation"]),
        },
        "triggers": canonical_triggers,
    }
