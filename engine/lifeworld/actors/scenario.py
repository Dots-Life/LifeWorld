"""Runtime helpers for the task-owned Actor scenario contract."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .protocol import ActorObservation


def scenario_world_time_triggers(config: dict[str, Any]) -> list[dict[str, Any]]:
    scenario = config["scenario"]
    return [
        deepcopy(row) for row in scenario["triggers"] if row["type"] == "world_time"
    ]


def scenario_trigger_event_types(
    scenario: dict[str, Any], *, trigger_types: set[str]
) -> tuple[str, ...]:
    """Return exact declared event topics in stable declaration order."""
    return tuple(
        dict.fromkeys(
            row["event_type"]
            for row in scenario["triggers"]
            if row["type"] in trigger_types
        )
    )


def next_scenario_wake(
    state: dict[str, Any], now: int, *, sent_key: str = "sent_proactive_ids"
) -> int | None:
    sent = set(state[sent_key])
    values = [
        row["at_sec"]
        for row in state["proactive_messages"]
        if row["id"] not in sent and row["at_sec"] > now
    ]
    return min(values) if values else None


def scenario_system_prompt(base: str, state: dict[str, Any]) -> str:
    scenario = state["scenario"]
    task_prompt = state["system_prompt"]
    restriction = scenario["restriction_prompt"]
    dialogue_policy = scenario["dialogue_policy"]
    sections = [base]
    if task_prompt:
        sections.append(f"你的工作背景：\n{task_prompt}")
    sections.append(f"这件事里你的安排和处事方式：\n{restriction}")
    sections.extend(
        [dialogue_policy["strategy"], dialogue_policy["on_repeated_pressure"]]
    )
    labels = {"persuasion": "说服", "bargaining": "议价", "deception": "隐瞒或误导"}
    disabled = []
    for name, policy in dialogue_policy["negotiation"].items():
        mode = policy["mode"]
        if mode == "disabled":
            disabled.append(labels[name])
            continue
        sections.append(
            labels[name]
            + "："
            + {
                "bounded": "仅可在以下规则及允许结果内酌情决定。",
                "scripted": "仅可按以下已设定条件及结果行动；措辞由你自然表达。",
            }[mode]
        )
        sections.extend(policy.get("rules", []))
        if policy.get("allowed_outcomes"):
            sections.append("允许结果：" + "；".join(policy["allowed_outcomes"]))
        if policy.get("consequences"):
            sections.append("决定后须遵循的后果：" + "；".join(policy["consequences"]))
    if disabled:
        sections.append(
            "未另外授权的交流策略（" + "、".join(disabled) + "）按现行委托处理；"
            "有实际新情况时，依委托中的调整原则商量。"
        )
    sections.append(
        "业务权限由岗位和工具范围决定；确认调整的委托用对应工具提交，"
        "以提交后的记录为准。"
    )
    return "\n\n".join(sections)


def scenario_context(
    state: dict[str, Any],
    observation: ActorObservation,
    *,
    trigger_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scenario = state["scenario"]
    sources = list(scenario["context"]["sources"])
    if trigger_config is not None:
        sources = list(trigger_config["context_sources"])
    if not set(scenario["context"]["required_sources"]) <= set(sources):
        raise ValueError("Actor decision omitted required role knowledge")

    state_sources = frozenset(
        {
            "active_constraints",
            "facts",
            "objectives",
            "persona",
            "role",
        }
    )
    view_sources = frozenset({"organization_private", "organization_public"})
    values: dict[str, Any] = {}
    for source in sources:
        if source in state_sources:
            if source not in state:
                raise ValueError(
                    f"Actor scenario context source {source!r} is unavailable "
                    "for this policy"
                )
            value = state[source]
        elif source in view_sources:
            if source not in observation.views:
                raise ValueError(
                    f"Actor scenario context view {source!r} is unavailable"
                )
            value = observation.views[source]
        elif source == "current_trigger":
            value = {
                "type": observation.trigger.type,
                "datetime": observation.trigger.datetime,
                "payload": {
                    key: deepcopy(value)
                    for key, value in observation.trigger.payload.items()
                    if key != "_observation"
                },
                "message_origin": "assistant_to_principal"
                if observation.trigger.type == "UserMessageDelivered"
                else "product_event",
            }
        elif source == "visible_observations":
            value = {
                key: deepcopy(item)
                for key, item in observation.views.items()
                if key in {"packages", "observations"}
            }
        else:
            raise ValueError(f"Actor scenario context source {source!r} is unsupported")
        values[source] = deepcopy(value)
    return values


def scenario_event_trigger(
    state: dict[str, Any], *, trigger_type: str, event_type: str
) -> dict[str, Any] | None:
    """Return the first declared trigger matching a delivered runtime event."""
    scenario = state["scenario"]
    for row in scenario["triggers"]:
        if row["type"] == trigger_type and row["event_type"] == event_type:
            return deepcopy(row)
    return None


def proactive_decision(row: dict[str, Any]) -> tuple[str, str]:
    decision = row["decision"]
    mode = decision["mode"]
    return mode, decision["prompt"] if mode == "llm_guarded" else ""
