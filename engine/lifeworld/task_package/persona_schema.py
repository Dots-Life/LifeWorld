"""Role-neutral character content and explicit Task-owned character projection."""

from copy import deepcopy
import json
import re

from ..apps.package_schema import AppPackageError


STRATEGY_FIELDS = {
    "dialogue_style",
    "decision_style",
    "principles",
    "negotiation_style",
    "decision_mode",
    "rules",
}


def validate_strategy(value):
    if not isinstance(value, dict) or set(value) != STRATEGY_FIELDS:
        raise AppPackageError(
            "Persona strategy requires dialogue_style, decision_style, principles and negotiation_style; role, authority and projection belong to Task"
        )
    for key in ("dialogue_style", "decision_style"):
        if not isinstance(value[key], str) or not value[key].strip():
            raise AppPackageError(f"Persona strategy.{key} must be non-empty text")
    if not isinstance(value["principles"], list) or not all(
        isinstance(x, str) and x.strip() for x in value["principles"]
    ):
        raise AppPackageError("Persona strategy.principles must contain text")
    negotiation = value["negotiation_style"]
    if (
        not isinstance(negotiation, dict)
        or set(negotiation) != {"persuasion", "bargaining", "deception"}
        or not all(isinstance(x, str) for x in negotiation.values())
    ):
        raise AppPackageError(
            "Persona negotiation_style describes persuasion/bargaining/deception preferences as text; it grants no permissions"
        )
    if value["decision_mode"] not in {"llm", "rules"} or not isinstance(
        value["rules"], list
    ):
        raise AppPackageError(
            "Persona strategy requires decision_mode llm/rules and explicit rules list"
        )
    if value["decision_mode"] == "llm" and value["rules"]:
        raise AppPackageError("LLM strategy cannot contain deterministic service rules")
    for rule in value["rules"]:
        if not isinstance(rule, dict) or set(rule) != {
            "keywords",
            "body",
            "subject",
            "delivery_delay_sec",
        }:
            raise AppPackageError(
                "Persona rule requires keywords, body, subject, delivery_delay_sec"
            )
        if not isinstance(rule["keywords"], list) or not all(
            isinstance(x, str) and x.strip() for x in rule["keywords"]
        ):
            raise AppPackageError("Persona rule keywords require text")
        if (
            not isinstance(rule["body"], str)
            or not rule["body"].strip()
            or not isinstance(rule["subject"], str)
        ):
            raise AppPackageError("Persona rule body/subject require text")
        if (
            type(rule["delivery_delay_sec"]) is not int
            or not 0 <= rule["delivery_delay_sec"] <= 86400
        ):
            raise AppPackageError("Persona rule delay must be an integer within a day")
    return deepcopy(value)


def selected_personal_facts(persona, fields):
    if not isinstance(fields, list) or len(fields) != len(set(fields)):
        raise AppPackageError(
            "Task persona_fields must be a unique list of field paths"
        )
    result = {"persona_id": persona["persona_id"]}
    for path in fields:
        if not isinstance(path, str) or not re.fullmatch(
            r"[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)*", path
        ):
            raise AppPackageError(
                "Task persona_fields requires explicit dotted field paths"
            )
        if path.split(".")[0] == "financial":
            raise AppPackageError(
                "Persona financial is initial asset input, not persistent knowledge; observe current financial facts through the authorized world projection"
            )
        source, target = persona, result
        parts = path.split(".")
        for index, part in enumerate(parts):
            if not isinstance(source, dict) or part not in source:
                raise AppPackageError(
                    f"Task persona_fields names missing field: {path}"
                )
            source = source[part]
            if index == len(parts) - 1:
                target[part] = deepcopy(source)
            else:
                target = target.setdefault(part, {})
    return result


def strategy_prompt(strategy, *, role):
    validate_strategy(strategy)
    mode = (
        "你是接受助理服务的用户。可在任务相关时以第一人称说明被允许观察的年龄、偏好及个人背景；不得编造未提供的个人事实。"
        if role == "principal"
        else "你以本次绑定的岗位身份办理业务。人物策略影响沟通和决策风格；不要主动披露与业务无关的年龄、家庭、资产或个人喜好。个人身份信息不是机构事实，不得用个人偏好覆盖岗位规则。"
    )
    return (
        mode
        + "\n人物策略仅是行为偏好，不授予权限；Task 岗位职责、明确业务约束、可观察事实和运行时授权优先。\n"
        + json.dumps(strategy, ensure_ascii=False, sort_keys=True)
    )


def validate_projection_ceiling(projection, ceiling, *, actor_id, organization_ref):
    """Task may narrow a role's observation scope, never widen its grants."""
    for key in (
        "subject_refs",
        "area_refs",
        "jurisdiction_refs",
        "organization_refs",
        "institution_refs",
        "route_refs",
        "resource_patterns",
    ):
        requested = set(projection.get(key, []))
        allowed = set(ceiling.get(key, []))
        if key == "subject_refs":
            allowed.add(actor_id)
        if not requested <= allowed:
            raise AppPackageError(
                f"{actor_id}: projection.{key} exceeds its Organization role observation grant"
            )
    if projection.get("allow_public") and not ceiling.get("allow_public"):
        raise AppPackageError(f"{actor_id}: projection.allow_public exceeds its role")
    if not set(ceiling.get("denied_fields", [])) <= set(
        projection.get("denied_fields", [])
    ):
        raise AppPackageError(f"{actor_id}: projection cannot remove denied fields")
    allowed_fields = set(ceiling.get("allowed_fields", []))
    if allowed_fields and (
        not projection.get("allowed_fields")
        or not set(projection["allowed_fields"]) <= allowed_fields
    ):
        raise AppPackageError(f"{actor_id}: projection.allowed_fields exceeds its role")
    if any(x != organization_ref for x in projection.get("organization_refs", [])):
        raise AppPackageError(
            f"{actor_id}: projection cannot observe another Organization"
        )
