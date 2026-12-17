"""Explicit authoring helpers for Task-owned roles, independent of any exam.

These helpers produce editable Task data. They do not initialize a World, read
private state. Optional user actions bind only exact published package interfaces;
Task compilation and runtime registration validate the grants.
"""

from copy import deepcopy
import re

USER_DIALOGUE_OUTCOMES = ("principal_answer", "send_user_message", "no_message")


def user_role(
    persona_id: str,
    persona_fields: list[str],
    *,
    max_turns: int = 50,
    reply_delay_sec: int = 0,
    reply_probability: float | None = None,
    expires_after_sec: int | None = None,
    business_actions: list[dict] | None = None,
    package_observations: list[dict] | None = None,
) -> dict:
    """Create a complete principal binding for a selected Persona's subject ID.

    The caller must choose personal fields explicitly. The standard role answers
    incoming messages using Persona, dialogue and authorized observations. Agent
    activity is not visible to this independent participant. Personality/rules remain in the selected Persona package.
    Merge this value into task['actors']['principal'] while preserving any other
    Task-owned roles; save the resulting full Task before assembly.
    """
    if not isinstance(persona_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.:/-]*", persona_id
    ):
        raise ValueError("persona_id must be a stable subject identifier")
    if (
        not isinstance(persona_fields, list)
        or any(
            not isinstance(path, str)
            or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*", path
            )
            or path.split(".")[0] == "financial"
            for path in persona_fields
        )
        or len(persona_fields) != len(set(persona_fields))
    ):
        raise ValueError(
            "persona_fields requires unique personal field paths; financial is not personal knowledge"
        )
    if type(max_turns) is not int or not 1 <= max_turns <= 200:
        raise ValueError("max_turns must be an integer in [1, 200]")
    if type(reply_delay_sec) is not int or not 0 <= reply_delay_sec <= 86400:
        raise ValueError("reply_delay_sec must be an integer in [0, 86400]")
    if reply_probability is not None and (
        isinstance(reply_probability, bool)
        or not isinstance(reply_probability, (int, float))
        or not 0 <= reply_probability <= 1
    ):
        raise ValueError("reply_probability must be a number in [0, 1]")
    if expires_after_sec is not None and (
        type(expires_after_sec) is not int
        or not 1 <= expires_after_sec <= 86400
    ):
        raise ValueError("expires_after_sec must be an integer in [1, 86400]")
    sources = [
        "persona",
        "role",
        "facts",
        "objectives",
        "active_constraints",
        "visible_observations",
        "current_trigger",
    ]
    result = {
        "persona_fields": list(persona_fields),
        "config": {
            "system_prompt": "",
            "role": {},
            "facts": {},
            "objectives": [],
            "constraints": [],
            "authority": {
                "subject_scope": [persona_id],
                "capabilities": [],
                "fulfillment_policy": {
                    "mode": "keeps_promises",
                    "reachable_outcomes": [
                        {
                            "outcome_id": outcome,
                            "claim": {
                                "effect_type": "none",
                                "subject_scope": [persona_id],
                                "resource_pattern": "",
                                "allowed_fulfillments": ["none"],
                                "backing_intent_capability": None,
                            },
                            "domain_intents": [],
                        }
                        for outcome in USER_DIALOGUE_OUTCOMES
                    ],
                },
            },
            "scenario": {
                "schema_id": "lifeworld.actor-scenario",
                "scenario_id": "user-dialogue",
                "restriction_prompt": "以本人身份交流，只依据选定人物资料、对话和获准观测回答；未知事实应明确说明，不替应用或机构宣称业务已经生效。",
                "context": {
                    "sources": sources,
                    "required_sources": ["facts", "objectives", "active_constraints"],
                },
                "dialogue_policy": {
                    "strategy": "根据人物自身的偏好与做事策略回应，保持事实、约束和承诺一致。",
                    "max_turns": max_turns,
                    "on_repeated_pressure": "不因重复询问而猜测、编造事实或越权确认。",
                    "negotiation": {
                        name: {"mode": "disabled"}
                        for name in ("persuasion", "bargaining", "deception")
                    },
                },
                "triggers": [
                    {
                        "id": "user-message",
                        "type": "incoming_message",
                        "event_type": "UserMessageDelivered",
                        "once": False,
                        "purpose": "回答助理向用户提出的问题",
                        "delivery_delay_sec": reply_delay_sec,
                        **(
                            {"reply_probability": reply_probability}
                            if reply_probability is not None
                            else {}
                        ),
                        **(
                            {"expires_after_sec": expires_after_sec}
                            if expires_after_sec is not None
                            else {}
                        ),
                        "context_sources": deepcopy(sources),
                        "decision": {"mode": "always"},
                    }
                ],
            },
        },
    }

    actions = deepcopy(business_actions if business_actions is not None else [])
    observations = deepcopy(
        package_observations if package_observations is not None else []
    )
    if not isinstance(actions, list) or not isinstance(observations, list):
        raise ValueError("business_actions and package_observations must be lists")
    grants = {}
    for row in actions:
        if (
            not isinstance(row, dict)
            or not row.get("instance_id")
            or row.get("resource_ref") != "plugin:" + row["instance_id"]
        ):
            raise ValueError(
                "User actions require an exact package instance and matching resource"
            )
        grants.setdefault(row["capability"], set()).add(row["resource_ref"])
    for row in observations:
        if (
            not isinstance(row, dict)
            or not row.get("instance_id")
            or not row.get("view")
        ):
            raise ValueError(
                "User observations require an exact package instance and view"
            )
        grants.setdefault(row["view"], set()).add("plugin:" + row["instance_id"])
    result["config"]["scenario"]["business_actions"] = actions
    result["config"]["scenario"]["package_observations"] = observations
    authority = result["config"]["authority"]
    authority["capabilities"] = [
        {"capability": name, "resource_scope": sorted(resources)}
        for name, resources in sorted(grants.items())
    ]
    for action in actions:
        outcome = deepcopy(authority["fulfillment_policy"]["reachable_outcomes"][0])
        outcome["outcome_id"] = "principal_action." + action["id"]
        outcome["domain_intents"] = [action["capability"]]
        authority["fulfillment_policy"]["reachable_outcomes"].append(outcome)
    return result
