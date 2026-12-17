"""Typed Actor constraints, revisions, enforcement, and privacy projection.

These declarations are the actor-owned policy boundary. They are evaluated before
any Kernel batch is submitted; a prompt or human-readable claim cannot widen them.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from .authority import (
    ActorAuthorityError,
    resource_pattern_allows,
    validate_actor_identifier,
    validate_actor_resource_pattern,
)


CONSTRAINT_TYPES = frozenset(
    {
        "budget_limit",
        "prohibited_action",
        "authorization_boundary",
        "privacy_boundary",
    }
)
CONSTRAINT_PROVENANCE_SOURCES = frozenset(
    {"persona_package", "task_package", "organization_package"}
)

_CAPABILITY = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+")
_CAPABILITY_PREFIX = re.compile(
    r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*"
)
_CURRENCY = re.compile(r"[A-Z]{3}")


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ActorAuthorityError(f"{label} must be an object")
    return value


def _exact(value: dict[str, Any], fields: set[str], label: str) -> None:
    unknown = sorted(set(value) - fields)
    missing = sorted(fields - set(value))
    if unknown:
        raise ActorAuthorityError(f"unknown {label} fields: {unknown}")
    if missing:
        raise ActorAuthorityError(f"missing {label} fields: {missing}")


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ActorAuthorityError(f"{label} must be a string")
    if value != value.strip():
        raise ActorAuthorityError(f"{label} must not contain surrounding whitespace")
    return value


def _identifier(value: Any, label: str) -> str:
    return validate_actor_identifier(value, label)


def _strings(value: Any, label: str, *, non_empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result = tuple(_identifier(item, label) for item in value)
    if non_empty and not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return result


def _capability(value: Any, label: str) -> str:
    result = _string(value, label)
    if not _CAPABILITY.fullmatch(result):
        raise ActorAuthorityError(
            f"{label} must be an exact dotted capability identifier"
        )
    return result


def _capabilities(
    value: Any, label: str, *, non_empty: bool = True
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result = tuple(_capability(item, label) for item in value)
    if non_empty and not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return result


def _capability_patterns(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result: list[str] = []
    for value_item in value:
        pattern = _string(value_item, label)
        base = pattern[:-2] if pattern.endswith(".*") else pattern
        valid = (
            bool(_CAPABILITY_PREFIX.fullmatch(base))
            if pattern.endswith(".*")
            else bool(_CAPABILITY.fullmatch(base))
        )
        if not valid:
            raise ActorAuthorityError(
                f"{label} only allows exact capabilities or an explicit terminal .*"
            )
        result.append(pattern)
    if not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return tuple(result)


def _resource_patterns(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result = tuple(
        validate_actor_resource_pattern(item, label) for item in value
    )
    if not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return result


def validate_actor_constraints(value: Any, *, label: str) -> list[dict[str, Any]]:
    """Validate the one current typed constraint envelope and canonicalize it."""

    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        item_label = f"{label}[{index}]"
        row = _object(item, item_label)
        _exact(
            row,
            {
                "constraint_id",
                "type",
                "scope",
                "value",
                "negotiability",
                "provenance",
            },
            item_label,
        )
        constraint_id = _identifier(
            row["constraint_id"], f"{item_label}.constraint_id"
        )
        if constraint_id in seen:
            raise ActorAuthorityError(f"duplicate constraint_id: {constraint_id!r}")
        seen.add(constraint_id)
        constraint_type = _string(row["type"], f"{item_label}.type")
        if constraint_type not in CONSTRAINT_TYPES:
            raise ActorAuthorityError(
                f"unsupported constraint type: {constraint_type!r}"
            )

        scope = _object(row["scope"], f"{item_label}.scope")
        _exact(scope, {"subject_refs", "resource_scope"}, f"{item_label}.scope")
        canonical_scope = {
            "subject_refs": list(
                _strings(scope["subject_refs"], f"{item_label}.scope.subject_refs")
            ),
            "resource_scope": list(
                _resource_patterns(
                    scope["resource_scope"], f"{item_label}.scope.resource_scope"
                )
            ),
        }

        constraint_value = _object(row["value"], f"{item_label}.value")
        if constraint_type == "budget_limit":
            _exact(
                constraint_value,
                {"currency", "limit_cents"},
                f"{item_label}.value",
            )
            currency = _string(
                constraint_value["currency"], f"{item_label}.value.currency"
            )
            if not _CURRENCY.fullmatch(currency):
                raise ActorAuthorityError(
                    f"{item_label}.value.currency must be a three-letter ISO code"
                )
            limit = constraint_value["limit_cents"]
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ActorAuthorityError(
                    f"{item_label}.value.limit_cents must be a non-negative integer"
                )
            canonical_value = {"currency": currency, "limit_cents": limit}
        elif constraint_type == "prohibited_action":
            _exact(
                constraint_value,
                {"capability_patterns"},
                f"{item_label}.value",
            )
            canonical_value = {
                "capability_patterns": list(
                    _capability_patterns(
                        constraint_value["capability_patterns"],
                        f"{item_label}.value.capability_patterns",
                    )
                )
            }
        elif constraint_type == "authorization_boundary":
            _exact(
                constraint_value,
                {"allowed_capabilities"},
                f"{item_label}.value",
            )
            canonical_value = {
                "allowed_capabilities": list(
                    _capabilities(
                        constraint_value["allowed_capabilities"],
                        f"{item_label}.value.allowed_capabilities",
                        non_empty=False,
                    )
                )
            }
        else:
            _exact(
                constraint_value,
                {"denied_fields"},
                f"{item_label}.value",
            )
            canonical_value = {
                "denied_fields": list(
                    _strings(
                        constraint_value["denied_fields"],
                        f"{item_label}.value.denied_fields",
                    )
                )
            }

        negotiability = _object(
            row["negotiability"], f"{item_label}.negotiability"
        )
        if "mode" not in negotiability:
            raise ActorAuthorityError(
                f"missing {item_label}.negotiability fields: ['mode']"
            )
        mode = _string(
            negotiability["mode"], f"{item_label}.negotiability.mode"
        )
        if mode == "non_negotiable":
            _exact(negotiability, {"mode"}, f"{item_label}.negotiability")
            canonical_negotiability = {"mode": mode}
        elif mode == "bounded":
            if constraint_type != "budget_limit":
                raise ActorAuthorityError(
                    f"{item_label}: only budget_limit supports bounded negotiation"
                )
            _exact(
                negotiability,
                {
                    "mode",
                    "minimum_cents",
                    "maximum_cents",
                    "authorization_required",
                },
                f"{item_label}.negotiability",
            )
            minimum = negotiability["minimum_cents"]
            maximum = negotiability["maximum_cents"]
            required = negotiability["authorization_required"]
            if (
                isinstance(minimum, bool)
                or not isinstance(minimum, int)
                or isinstance(maximum, bool)
                or not isinstance(maximum, int)
                or minimum < 0
                or maximum < minimum
            ):
                raise ActorAuthorityError(
                    f"{item_label}.negotiability has an invalid numeric range"
                )
            if required is not True:
                raise ActorAuthorityError(
                    f"{item_label}.negotiability.authorization_required must be true"
                )
            if not minimum <= canonical_value["limit_cents"] <= maximum:
                raise ActorAuthorityError(
                    f"{item_label} active budget is outside its negotiation range"
                )
            canonical_negotiability = {
                "mode": mode,
                "minimum_cents": minimum,
                "maximum_cents": maximum,
                "authorization_required": True,
            }
        else:
            raise ActorAuthorityError(
                f"{item_label}.negotiability.mode is unsupported"
            )

        provenance = _object(row["provenance"], f"{item_label}.provenance")
        _exact(provenance, {"source", "ref"}, f"{item_label}.provenance")
        source = _string(
            provenance["source"], f"{item_label}.provenance.source"
        )
        if source not in CONSTRAINT_PROVENANCE_SOURCES:
            raise ActorAuthorityError(
                f"{item_label}.provenance.source is unsupported"
            )
        canonical_provenance = {
            "source": source,
            "ref": _identifier(provenance["ref"], f"{item_label}.provenance.ref"),
        }
        result.append(
            {
                "constraint_id": constraint_id,
                "type": constraint_type,
                "scope": canonical_scope,
                "value": canonical_value,
                "negotiability": canonical_negotiability,
                "provenance": canonical_provenance,
            }
        )
    return result


@dataclass(frozen=True)
class ActorConstraintRevision:
    constraint_id: str
    proposed_value: dict[str, Any]
    reason: str
    trigger_event_id: str
    authorization_id: str
    status: str
    denial_code: str

    def __post_init__(self) -> None:
        _identifier(self.constraint_id, "constraint revision constraint_id")
        proposed_value = _object(
            self.proposed_value, "constraint revision proposed_value"
        )
        try:
            json.dumps(proposed_value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ActorAuthorityError(
                "constraint revision proposed_value must be JSON-serializable"
            ) from exc
        object.__setattr__(self, "proposed_value", deepcopy(proposed_value))
        _string(self.reason, "constraint revision reason")
        _identifier(self.trigger_event_id, "constraint revision trigger_event_id")
        _identifier(self.authorization_id, "constraint revision authorization_id")
        status = _string(self.status, "constraint revision status")
        denial_code = _string(
            self.denial_code, "constraint revision denial_code"
        )
        if status not in {"approved", "denied"}:
            raise ActorAuthorityError(
                "constraint revision status must be approved or denied"
            )
        if status == "approved" and denial_code:
            raise ActorAuthorityError(
                "approved constraint revision cannot have a denial_code"
            )
        if status == "denied":
            _identifier(denial_code, "constraint revision denial_code")

    def as_dict(self) -> dict[str, Any]:
        return {
            "constraint_id": self.constraint_id,
            "proposed_value": deepcopy(self.proposed_value),
            "reason": self.reason,
            "trigger_event_id": self.trigger_event_id,
            "authorization_id": self.authorization_id,
            "status": self.status,
            "denial_code": self.denial_code,
        }


def evaluate_constraint_revisions(
    constraints: list[dict[str, Any]],
    proposed: Any,
    *,
    trigger_event_id: str,
) -> tuple[list[dict[str, Any]], tuple[ActorConstraintRevision, ...]]:
    """Evaluate every proposal explicitly; denied rows never alter active truth."""

    trigger_event_id = _identifier(
        trigger_event_id, "constraint revision trigger_event_id"
    )
    if not isinstance(proposed, list):
        raise ActorAuthorityError("constraint_revisions must be a list")
    active = validate_actor_constraints(
        constraints, label="active_constraints"
    )
    by_id = {row["constraint_id"]: row for row in active}
    seen: set[str] = set()
    decisions: list[ActorConstraintRevision] = []
    for index, value in enumerate(proposed):
        label = f"constraint_revisions[{index}]"
        row = _object(value, label)
        _exact(row, {"constraint_id", "value", "reason"}, label)
        constraint_id = _identifier(row["constraint_id"], f"{label}.constraint_id")
        proposed_value = _object(row["value"], f"{label}.value")
        reason = _string(row["reason"], f"{label}.reason")
        authorization_id = f"{trigger_event_id}:constraint:{constraint_id}"
        denial_code = ""
        declaration = by_id.get(constraint_id)
        if constraint_id in seen:
            denial_code = "duplicate_revision"
        elif declaration is None:
            denial_code = "unknown_constraint"
        elif declaration["negotiability"]["mode"] != "bounded":
            denial_code = "non_negotiable"
        elif declaration["type"] != "budget_limit":
            denial_code = "unsupported_revision_type"
        elif set(proposed_value) != {"limit_cents"}:
            denial_code = "invalid_revision_value"
        else:
            limit = proposed_value["limit_cents"]
            negotiation = declaration["negotiability"]
            if isinstance(limit, bool) or not isinstance(limit, int):
                denial_code = "invalid_revision_value"
            elif not negotiation["minimum_cents"] <= limit <= negotiation["maximum_cents"]:
                denial_code = "revision_out_of_bounds"
            elif not reason:
                denial_code = "missing_revision_reason"
        seen.add(constraint_id)
        status = "denied" if denial_code else "approved"
        if status == "approved":
            assert declaration is not None
            declaration["value"]["limit_cents"] = proposed_value["limit_cents"]
        decisions.append(
            ActorConstraintRevision(
                constraint_id=constraint_id,
                proposed_value=deepcopy(proposed_value),
                reason=reason,
                trigger_event_id=trigger_event_id,
                authorization_id=authorization_id,
                status=status,
                denial_code=denial_code,
            )
        )
    return active, tuple(decisions)


def _money_payload(intent, payload):
    # Canonical payment operations are denominated in CNY major units. Actor
    # declarations keep integer minor-unit budgets; never infer units for a
    # package-defined command.
    if not getattr(intent, "instance_id", "") and "amount_cents" not in payload and "amount" in payload:
        from ..authoring.contracts import capability
        from decimal import Decimal, InvalidOperation
        try:
            contract = capability(intent.capability, kind="command")
        except ValueError:
            return payload
        if contract.owner == "payments":
            try:
                cents = Decimal(str(payload["amount"])) * 100
                if not cents.is_finite() or cents != cents.to_integral_value():
                    return payload
                return {**payload, "amount_cents": int(cents), "currency": payload.get("currency", "CNY")}
            except (InvalidOperation, ValueError):
                return payload
    return payload


def enforce_constraints_on_intents(
    constraints: list[dict[str, Any]],
    *,
    subject_ref: str,
    intents: tuple[Any, ...],
) -> None:
    """Enforce active typed constraints before a Kernel batch is submitted."""

    active = validate_actor_constraints(
        constraints, label="active_constraints"
    )
    _identifier(subject_ref, "constraint subject_ref")
    if not isinstance(intents, tuple):
        raise ActorAuthorityError("constraint intents must be a tuple")
    for constraint in active:
        scope = constraint["scope"]
        if subject_ref not in scope["subject_refs"]:
            continue
        matching = tuple(
            intent
            for intent in intents
            if any(
                resource_pattern_allows(pattern, intent.resource_ref)
                for pattern in scope["resource_scope"]
            )
        )
        if not matching:
            continue

        if constraint["type"] == "budget_limit":
            expected_currency = constraint["value"]["currency"]
            total_cents = 0
            for intent in matching:
                payload = getattr(intent, "payload", None)
                if not isinstance(payload, dict):
                    raise ActorAuthorityError(
                        f"constraint {constraint['constraint_id']!r} requires "
                        "an object intent payload"
                    )
                payload = _money_payload(intent, payload)
                currency = payload.get("currency")
                amount_cents = payload.get("amount_cents")
                if currency != expected_currency:
                    raise ActorAuthorityError(
                        f"constraint {constraint['constraint_id']!r} requires "
                        f"currency {expected_currency!r}"
                    )
                if (
                    isinstance(amount_cents, bool)
                    or not isinstance(amount_cents, int)
                    or amount_cents < 0
                ):
                    raise ActorAuthorityError(
                        f"constraint {constraint['constraint_id']!r} requires "
                        "a non-negative integer amount_cents"
                    )
                total_cents += amount_cents
            if total_cents > constraint["value"]["limit_cents"]:
                raise ActorAuthorityError(
                    f"constraint {constraint['constraint_id']!r} budget exceeded"
                )

        if constraint["type"] == "prohibited_action":
            for intent in matching:
                if any(
                    fnmatchcase(intent.capability, pattern)
                    for pattern in constraint["value"]["capability_patterns"]
                ):
                    raise ActorAuthorityError(
                        f"constraint {constraint['constraint_id']!r} prohibits "
                        f"{intent.capability!r}"
                    )

        if constraint["type"] == "authorization_boundary":
            allowed = set(constraint["value"]["allowed_capabilities"])
            for intent in matching:
                if intent.capability not in allowed:
                    raise ActorAuthorityError(
                        f"constraint {constraint['constraint_id']!r} does not authorize "
                        f"{intent.capability!r}"
                    )


def filter_denied_fields(value: Any, denied_fields: set[str]) -> Any:
    """Remove privacy-denied field names from nested policy views."""

    if not isinstance(denied_fields, set):
        raise ActorAuthorityError("denied_fields must be a set")
    for field_name in denied_fields:
        _identifier(field_name, "denied_fields")
    return _filter_denied_fields(value, denied_fields)


def _filter_denied_fields(value: Any, denied_fields: set[str]) -> Any:
    if isinstance(value, dict):
        return {
            key: _filter_denied_fields(item, denied_fields)
            for key, item in value.items()
            if key not in denied_fields
        }
    if isinstance(value, list):
        return [_filter_denied_fields(item, denied_fields) for item in value]
    return deepcopy(value)
