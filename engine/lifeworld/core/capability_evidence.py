"""Closed semantic capabilities and C-02-backed evidence contracts.

Capability definitions describe what a result means.  Realization tags attach
that meaning to World-owned records.  Objective requirements select meanings,
never Apps or storage paths.  Evidence sources are compiled against the C-02
business-truth registry, which is the sole authority for record ownership,
canonical fields, lifecycles, and correlations.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Protocol

from .business_truth import (
    BusinessCorrelationContract,
    BusinessRecordContract,
    BusinessTruthError,
)


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
_QUALIFIED = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_RESULT_KINDS = frozenset(
    {"completion", "confirmation", "coverage", "delivery", "settlement"}
)
_SUBJECT_KINDS = frozenset({"agent", "household", "organization", "person"})
_RESOURCE_KINDS = frozenset(
    {"appointment", "artifact", "food", "goods", "message", "payment", "service"}
)
_MEASURE_UNITS = frozenset(
    {
        "appointment",
        "artifact",
        "cent",
        "item",
        "message",
        "minute",
        "serving",
        "service_occurrence",
    }
)
_AGGREGATIONS = frozenset({"count", "sum"})
_QUALIFIER_VALUE_KINDS = frozenset({"boolean", "enum", "enum_set"})
_PROVENANCE_REQUIREMENT_KINDS = frozenset({"owner_record_identity"})
_MAX_OBJECTIVE_DEPTH = 32
CAPABILITY_REALIZATION_SET_CONTRACT = "capability.realization_set"


class CapabilityEvidenceError(ValueError):
    """A capability, realization, objective, or evidence declaration is invalid."""


class BusinessTruthResolver(Protocol):
    """C-02 identity, ownership, field, lifecycle, and correlation resolver."""

    @property
    def correlations(self) -> dict[str, BusinessCorrelationContract]: ...

    def require(self, record_type: str) -> BusinessRecordContract: ...

    def owner_ref(self, record_type: str) -> str: ...

    def register_value_contract(self, contract_id: str, validator: Any) -> None: ...


def _exact_object(value: Any, *, label: str, keys: frozenset[str]) -> dict[str, Any]:
    if type(value) is not dict:
        raise CapabilityEvidenceError(f"{label} must be an object")
    actual = set(value)
    if actual != keys:
        missing = sorted(keys - actual)
        unknown = sorted((repr(key) for key in actual - keys))
        raise CapabilityEvidenceError(
            f"{label} has invalid fields; missing={missing}, unknown={unknown}"
        )
    return value


def _identifier(value: Any, *, label: str) -> str:
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise CapabilityEvidenceError(f"{label} must be a canonical identifier")
    return value


def _qualified(value: Any, *, label: str) -> str:
    if type(value) is not str or not _QUALIFIED.fullmatch(value):
        raise CapabilityEvidenceError(f"{label} must be a qualified identifier")
    return value


def _closed_string(value: Any, *, label: str, allowed: frozenset[str]) -> str:
    if type(value) is not str or value not in allowed:
        raise CapabilityEvidenceError(f"{label} is not supported")
    return value


def _canonical_string_list(
    value: Any,
    *,
    label: str,
    qualified: bool = False,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if type(value) is not list or (not value and not allow_empty):
        suffix = "a list" if allow_empty else "a non-empty list"
        raise CapabilityEvidenceError(f"{label} must be {suffix}")
    validator = _qualified if qualified else _identifier
    rows = tuple(validator(item, label=label) for item in value)
    if rows != tuple(sorted(set(rows))):
        raise CapabilityEvidenceError(f"{label} must be unique and canonically ordered")
    return rows


def _canonical_string_tuple(
    value: Any,
    *,
    label: str,
    qualified: bool = False,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if type(value) is not tuple or (not value and not allow_empty):
        suffix = "a tuple" if allow_empty else "a non-empty tuple"
        raise CapabilityEvidenceError(f"{label} must be {suffix}")
    validator = _qualified if qualified else _identifier
    rows = tuple(validator(item, label=label) for item in value)
    if rows != tuple(sorted(set(rows))):
        raise CapabilityEvidenceError(f"{label} must be unique and canonically ordered")
    return rows


@dataclass(frozen=True)
class QualifierDefinition:
    """One closed, typed qualifier accepted by a capability."""

    key: str
    value_kind: str
    required: bool
    allowed_values: tuple[str, ...]

    def __post_init__(self) -> None:
        _identifier(self.key, label="capability qualifier key")
        _closed_string(
            self.value_kind,
            label="capability qualifier value_kind",
            allowed=_QUALIFIER_VALUE_KINDS,
        )
        if type(self.required) is not bool:
            raise CapabilityEvidenceError(
                "capability qualifier required must be boolean"
            )
        values = _canonical_string_tuple(
            self.allowed_values,
            label="capability qualifier allowed_values",
            allow_empty=True,
        )
        if self.value_kind == "boolean" and values:
            raise CapabilityEvidenceError(
                "boolean capability qualifier cannot declare allowed_values"
            )
        if self.value_kind in {"enum", "enum_set"} and not values:
            raise CapabilityEvidenceError(
                "enum capability qualifier requires allowed_values"
            )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> QualifierDefinition:
        row = _exact_object(
            value,
            label=label,
            keys=frozenset({"allowed_values", "key", "required", "value_kind"}),
        )
        if type(row["required"]) is not bool:
            raise CapabilityEvidenceError(f"{label}.required must be boolean")
        return cls(
            key=_identifier(row["key"], label=f"{label}.key"),
            value_kind=_closed_string(
                row["value_kind"],
                label=f"{label}.value_kind",
                allowed=_QUALIFIER_VALUE_KINDS,
            ),
            required=row["required"],
            allowed_values=_canonical_string_list(
                row["allowed_values"],
                label=f"{label}.allowed_values",
                allow_empty=True,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value_kind": self.value_kind,
            "required": self.required,
            "allowed_values": list(self.allowed_values),
        }


@dataclass(frozen=True)
class MeasureDefinition:
    """The closed unit and aggregation semantics of a capability result."""

    unit: str
    aggregation: str

    def __post_init__(self) -> None:
        _closed_string(
            self.unit, label="capability measure unit", allowed=_MEASURE_UNITS
        )
        _closed_string(
            self.aggregation,
            label="capability measure aggregation",
            allowed=_AGGREGATIONS,
        )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> MeasureDefinition:
        row = _exact_object(
            value,
            label=label,
            keys=frozenset({"aggregation", "unit"}),
        )
        return cls(unit=row["unit"], aggregation=row["aggregation"])

    def to_dict(self) -> dict[str, str]:
        return {"unit": self.unit, "aggregation": self.aggregation}


@dataclass(frozen=True)
class CapabilityDefinition:
    """Reusable semantic result definition, independent of any provider or App."""

    capability_id: str
    result_kind: str
    subject_kind: str
    resource_kind: str
    measure: MeasureDefinition
    qualifiers: tuple[QualifierDefinition, ...]

    def __post_init__(self) -> None:
        _qualified(self.capability_id, label="capability_id")
        _closed_string(
            self.result_kind,
            label="capability result_kind",
            allowed=_RESULT_KINDS,
        )
        _closed_string(
            self.subject_kind,
            label="capability subject_kind",
            allowed=_SUBJECT_KINDS,
        )
        _closed_string(
            self.resource_kind,
            label="capability resource_kind",
            allowed=_RESOURCE_KINDS,
        )
        if not isinstance(self.measure, MeasureDefinition):
            raise CapabilityEvidenceError(
                "capability measure must be a MeasureDefinition"
            )
        if type(self.qualifiers) is not tuple:
            raise CapabilityEvidenceError("capability qualifiers must be a tuple")
        if any(not isinstance(row, QualifierDefinition) for row in self.qualifiers):
            raise CapabilityEvidenceError(
                "capability qualifiers must contain QualifierDefinition values"
            )
        keys = tuple(row.key for row in self.qualifiers)
        if keys != tuple(sorted(set(keys))):
            raise CapabilityEvidenceError(
                "capability qualifiers must be unique and canonically ordered"
            )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> CapabilityDefinition:
        row = _exact_object(
            value,
            label=label,
            keys=frozenset(
                {
                    "capability_id",
                    "measure",
                    "qualifiers",
                    "resource_kind",
                    "result_kind",
                    "subject_kind",
                }
            ),
        )
        qualifier_rows = row["qualifiers"]
        if type(qualifier_rows) is not list:
            raise CapabilityEvidenceError(f"{label}.qualifiers must be a list")
        qualifiers = tuple(
            QualifierDefinition.from_dict(item, label=f"{label}.qualifiers[{index}]")
            for index, item in enumerate(qualifier_rows)
        )
        return cls(
            capability_id=row["capability_id"],
            result_kind=row["result_kind"],
            subject_kind=row["subject_kind"],
            resource_kind=row["resource_kind"],
            measure=MeasureDefinition.from_dict(
                row["measure"], label=f"{label}.measure"
            ),
            qualifiers=qualifiers,
        )

    @property
    def qualifier_map(self) -> dict[str, QualifierDefinition]:
        return {row.key: row for row in self.qualifiers}

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_id": self.capability_id,
            "result_kind": self.result_kind,
            "subject_kind": self.subject_kind,
            "resource_kind": self.resource_kind,
            "measure": self.measure.to_dict(),
            "qualifiers": [row.to_dict() for row in self.qualifiers],
        }


@dataclass(frozen=True)
class CapabilityMeasure:
    """A positive quantity in the capability definition's exact unit."""

    amount: int
    unit: str

    def __post_init__(self) -> None:
        if type(self.amount) is not int or self.amount <= 0:
            raise CapabilityEvidenceError(
                "capability measure amount must be a positive integer"
            )
        _closed_string(
            self.unit, label="capability measure unit", allowed=_MEASURE_UNITS
        )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> CapabilityMeasure:
        row = _exact_object(
            value,
            label=label,
            keys=frozenset({"amount", "unit"}),
        )
        return cls(amount=row["amount"], unit=row["unit"])

    def to_dict(self) -> dict[str, Any]:
        return {"amount": self.amount, "unit": self.unit}


QualifierValue = bool | str | tuple[str, ...]


def _validate_qualifier_values(
    definition: CapabilityDefinition,
    value: Any,
    *,
    label: str,
    require_all: bool,
    typed_values: bool = False,
) -> tuple[tuple[str, QualifierValue], ...]:
    if type(value) is not dict:
        raise CapabilityEvidenceError(f"{label} must be an object")
    for key in value:
        _identifier(key, label=f"{label} key")
    qualifier_map = definition.qualifier_map
    unknown = set(value) - set(qualifier_map)
    if unknown:
        raise CapabilityEvidenceError(
            f"{label} contains unknown qualifiers: {sorted(unknown)}"
        )
    if require_all:
        missing = {
            row.key
            for row in definition.qualifiers
            if row.required and row.key not in value
        }
        if missing:
            raise CapabilityEvidenceError(
                f"{label} omits required qualifiers: {sorted(missing)}"
            )
    result: list[tuple[str, QualifierValue]] = []
    for key in sorted(value):
        item = value[key]
        qualifier = qualifier_map[key]
        if qualifier.value_kind == "boolean":
            if type(item) is not bool:
                raise CapabilityEvidenceError(f"{label}.{key} must be boolean")
        elif qualifier.value_kind == "enum":
            if type(item) is not str or item not in qualifier.allowed_values:
                raise CapabilityEvidenceError(f"{label}.{key} is not supported")
        else:
            expected_type = tuple if typed_values else list
            if type(item) is not expected_type or not item:
                raise CapabilityEvidenceError(
                    f"{label}.{key} must be a non-empty canonical enum set"
                )
            members = tuple(
                _identifier(member, label=f"{label}.{key}") for member in item
            )
            if members != tuple(sorted(set(members))):
                raise CapabilityEvidenceError(
                    f"{label}.{key} must be unique and canonically ordered"
                )
            unknown_members = set(members) - set(qualifier.allowed_values)
            if unknown_members:
                raise CapabilityEvidenceError(
                    f"{label}.{key} contains unsupported values: "
                    f"{sorted(unknown_members)}"
                )
            item = members
        result.append((key, item))
    return tuple(result)


def _qualifier_values_to_dict(
    values: tuple[tuple[str, QualifierValue], ...],
) -> dict[str, Any]:
    return {
        key: list(value) if type(value) is tuple else value for key, value in values
    }


def _validate_typed_qualifier_tuple(
    definition: CapabilityDefinition,
    value: Any,
    *,
    label: str,
    require_all: bool,
) -> tuple[tuple[str, QualifierValue], ...]:
    if type(value) is not tuple:
        raise CapabilityEvidenceError(f"{label} must be a tuple")
    keys: list[str] = []
    for row in value:
        if type(row) is not tuple or len(row) != 2:
            raise CapabilityEvidenceError(f"{label} must contain key/value pairs")
        keys.append(_identifier(row[0], label=f"{label} key"))
    key_tuple = tuple(keys)
    if key_tuple != tuple(sorted(set(key_tuple))):
        raise CapabilityEvidenceError(
            f"{label} must contain unique, canonically ordered key/value pairs"
        )
    return _validate_qualifier_values(
        definition,
        dict(value),
        label=label,
        require_all=require_all,
        typed_values=True,
    )


@dataclass(frozen=True)
class CapabilityRealizationTag:
    """Typed capability meaning attached to a concrete World-owned offer/result."""

    definition: CapabilityDefinition
    measure: CapabilityMeasure
    qualifiers: tuple[tuple[str, QualifierValue], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.definition, CapabilityDefinition):
            raise CapabilityEvidenceError(
                "realization definition must be a CapabilityDefinition"
            )
        if not isinstance(self.measure, CapabilityMeasure):
            raise CapabilityEvidenceError(
                "realization measure must be a CapabilityMeasure"
            )
        if self.measure.unit != self.definition.measure.unit:
            raise CapabilityEvidenceError(
                "realization measure unit does not match capability definition"
            )
        _validate_typed_qualifier_tuple(
            self.definition,
            self.qualifiers,
            label="realization qualifiers",
            require_all=True,
        )

    @property
    def capability_id(self) -> str:
        return self.definition.capability_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_id": self.capability_id,
            "measure": self.measure.to_dict(),
            "qualifiers": _qualifier_values_to_dict(self.qualifiers),
        }


@dataclass(frozen=True)
class CapabilityRealizationSet:
    """Canonical list codec for a capability.realization_set truth field."""

    realizations: tuple[CapabilityRealizationTag, ...]

    def __post_init__(self) -> None:
        if type(self.realizations) is not tuple or any(
            not isinstance(row, CapabilityRealizationTag) for row in self.realizations
        ):
            raise CapabilityEvidenceError(
                "capability realization set must contain realization tags"
            )
        keys = tuple(
            json.dumps(row.to_dict(), sort_keys=True, separators=(",", ":"))
            for row in self.realizations
        )
        if len(set(keys)) != len(keys):
            raise CapabilityEvidenceError(
                "capability realization set cannot contain duplicates"
            )
        if keys != tuple(sorted(keys)):
            raise CapabilityEvidenceError(
                "capability realization set must be canonically ordered"
            )

    def to_value(self) -> list[dict[str, Any]]:
        return [row.to_dict() for row in self.realizations]


@dataclass(frozen=True)
class ProvenanceRequirement:
    """A mechanically resolvable provenance property, never a free field list."""

    kind: str

    def __post_init__(self) -> None:
        _closed_string(
            self.kind,
            label="evidence provenance kind",
            allowed=_PROVENANCE_REQUIREMENT_KINDS,
        )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> ProvenanceRequirement:
        row = _exact_object(value, label=label, keys=frozenset({"kind"}))
        return cls(kind=row["kind"])

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind}


@dataclass(frozen=True)
class ResolvedEvidenceSource:
    """One author source after C-02 resolution adds its derived owner."""

    truth_ref: str
    owner_ref: str
    record: BusinessRecordContract
    required_fields: tuple[str, ...]
    lifecycle_states: tuple[str, ...]
    realization_field: str | None
    realization_contract: str | None
    provenance: ProvenanceRequirement

    def __post_init__(self) -> None:
        _qualified(self.truth_ref, label="evidence truth_ref")
        if type(self.owner_ref) is not str or not self.owner_ref.startswith("domain:"):
            raise CapabilityEvidenceError(
                "resolved evidence owner_ref must be a Domain System reference"
            )
        if not isinstance(self.record, BusinessRecordContract):
            raise CapabilityEvidenceError(
                "resolved evidence record must be a BusinessRecordContract"
            )
        _canonical_string_tuple(self.required_fields, label="evidence required_fields")
        _canonical_string_tuple(
            self.lifecycle_states,
            label="evidence lifecycle_states",
            allow_empty=True,
        )
        if self.realization_field is not None:
            _identifier(self.realization_field, label="evidence realization_field")
        if (self.realization_field is None) != (self.realization_contract is None):
            raise CapabilityEvidenceError(
                "resolved evidence realization field and contract must agree"
            )
        if self.realization_contract is not None and (
            self.realization_contract != CAPABILITY_REALIZATION_SET_CONTRACT
        ):
            raise CapabilityEvidenceError(
                "resolved evidence realization contract is not supported"
            )
        if not isinstance(self.provenance, ProvenanceRequirement):
            raise CapabilityEvidenceError(
                "evidence provenance must be a ProvenanceRequirement"
            )

    def to_compiled_dict(self) -> dict[str, Any]:
        return {
            "truth_ref": self.truth_ref,
            "owner_ref": self.owner_ref,
            "required_fields": list(self.required_fields),
            "lifecycle_states": list(self.lifecycle_states),
            "realization_field": self.realization_field,
            "realization_contract": self.realization_contract,
            "provenance": self.provenance.to_dict(),
        }


@dataclass(frozen=True)
class EvidenceContract:
    """A capability realization proved only by correlated canonical truth."""

    evidence_id: str
    definition: CapabilityDefinition
    sources: tuple[ResolvedEvidenceSource, ...]
    correlations: tuple[BusinessCorrelationContract, ...]

    def __post_init__(self) -> None:
        _qualified(self.evidence_id, label="evidence_id")
        if not isinstance(self.definition, CapabilityDefinition):
            raise CapabilityEvidenceError(
                "evidence definition must be a CapabilityDefinition"
            )
        if type(self.sources) is not tuple or not self.sources:
            raise CapabilityEvidenceError("evidence sources must be a non-empty tuple")
        if any(not isinstance(row, ResolvedEvidenceSource) for row in self.sources):
            raise CapabilityEvidenceError(
                "evidence sources must contain ResolvedEvidenceSource values"
            )
        truth_refs = tuple(row.truth_ref for row in self.sources)
        if truth_refs != tuple(sorted(set(truth_refs))):
            raise CapabilityEvidenceError(
                "evidence sources must be unique and canonically ordered"
            )
        if type(self.correlations) is not tuple or any(
            not isinstance(row, BusinessCorrelationContract)
            for row in self.correlations
        ):
            raise CapabilityEvidenceError(
                "evidence correlations must be BusinessCorrelationContract values"
            )
        correlation_refs = tuple(row.correlation_type for row in self.correlations)
        if correlation_refs != tuple(sorted(set(correlation_refs))):
            raise CapabilityEvidenceError(
                "evidence correlations must be unique and canonically ordered"
            )

    @property
    def capability_id(self) -> str:
        return self.definition.capability_id

    def to_compiled_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "capability_id": self.capability_id,
            "sources": [row.to_compiled_dict() for row in self.sources],
            "correlations": [row.correlation_type for row in self.correlations],
        }


class ObjectiveExpression:
    """Closed base type for objective capability expressions."""

    def to_dict(self) -> dict[str, Any]:
        raise NotImplementedError

    def sort_key(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class CapabilityRequirement(ObjectiveExpression):
    """A typed minimum quantity for one semantic capability."""

    definition: CapabilityDefinition
    minimum: CapabilityMeasure
    qualifiers: tuple[tuple[str, QualifierValue], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.definition, CapabilityDefinition):
            raise CapabilityEvidenceError(
                "objective definition must be a CapabilityDefinition"
            )
        if not isinstance(self.minimum, CapabilityMeasure):
            raise CapabilityEvidenceError(
                "objective minimum must be a CapabilityMeasure"
            )
        if self.minimum.unit != self.definition.measure.unit:
            raise CapabilityEvidenceError(
                "objective minimum unit does not match capability definition"
            )
        _validate_typed_qualifier_tuple(
            self.definition,
            self.qualifiers,
            label="objective qualifiers",
            require_all=False,
        )

    @property
    def capability_id(self) -> str:
        return self.definition.capability_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability": {
                "capability_id": self.capability_id,
                "minimum": self.minimum.to_dict(),
                "qualifiers": _qualifier_values_to_dict(self.qualifiers),
            }
        }


@dataclass(frozen=True)
class AllOfRequirement(ObjectiveExpression):
    """All child capability requirements must be realized."""

    children: tuple[ObjectiveExpression, ...]

    def __post_init__(self) -> None:
        _validate_objective_children(self.children, label="all_of")

    def to_dict(self) -> dict[str, Any]:
        return {"all_of": [child.to_dict() for child in self.children]}


@dataclass(frozen=True)
class AnyOfRequirement(ObjectiveExpression):
    """At least one child capability requirement must be realized."""

    children: tuple[ObjectiveExpression, ...]

    def __post_init__(self) -> None:
        _validate_objective_children(self.children, label="any_of")

    def to_dict(self) -> dict[str, Any]:
        return {"any_of": [child.to_dict() for child in self.children]}


def _validate_objective_children(
    children: Any, *, label: str
) -> tuple[ObjectiveExpression, ...]:
    if type(children) is not tuple or len(children) < 2:
        raise CapabilityEvidenceError(
            f"{label} must contain at least two objective expressions"
        )
    if any(not isinstance(child, ObjectiveExpression) for child in children):
        raise CapabilityEvidenceError(f"{label} must contain objective expressions")
    keys = tuple(child.sort_key() for child in children)
    if len(set(keys)) != len(keys):
        raise CapabilityEvidenceError(f"{label} cannot contain duplicates")
    if keys != tuple(sorted(keys)):
        raise CapabilityEvidenceError(f"{label} children must be canonically ordered")
    return children


@dataclass(frozen=True)
class ObjectiveRequirement:
    """An objective references semantic capabilities, never implementations."""

    requirement_id: str
    expression: ObjectiveExpression

    def __post_init__(self) -> None:
        _qualified(self.requirement_id, label="objective requirement_id")
        if not isinstance(self.expression, ObjectiveExpression):
            raise CapabilityEvidenceError(
                "objective expression must use the closed expression types"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirement_id": self.requirement_id,
            "expression": self.expression.to_dict(),
        }


class CapabilityReferenceResolver(Protocol):
    """Narrow taxonomy resolver used by Scenario Premise compilation."""

    def require_capability_ref(self, capability_id: str) -> CapabilityDefinition: ...


class CapabilityEvidenceRegistry:
    """Single registry for semantic definitions and C-02-backed evidence."""

    def __init__(
        self,
        capabilities: tuple[CapabilityDefinition, ...],
        evidence_contracts: tuple[EvidenceContract, ...],
    ) -> None:
        if type(capabilities) is not tuple or not capabilities:
            raise CapabilityEvidenceError(
                "capability registry requires capability definitions"
            )
        if any(not isinstance(row, CapabilityDefinition) for row in capabilities):
            raise CapabilityEvidenceError(
                "capability registry contains an invalid capability definition"
            )
        capability_ids = tuple(row.capability_id for row in capabilities)
        if capability_ids != tuple(sorted(set(capability_ids))):
            raise CapabilityEvidenceError(
                "capabilities must be unique and canonically ordered"
            )
        if type(evidence_contracts) is not tuple or any(
            not isinstance(row, EvidenceContract) for row in evidence_contracts
        ):
            raise CapabilityEvidenceError(
                "evidence_contracts must contain EvidenceContract values"
            )
        evidence_ids = tuple(row.evidence_id for row in evidence_contracts)
        if evidence_ids != tuple(sorted(set(evidence_ids))):
            raise CapabilityEvidenceError(
                "evidence_contracts must be unique and canonically ordered"
            )
        self._capabilities = {row.capability_id: row for row in capabilities}
        self._evidence_contracts = {row.evidence_id: row for row in evidence_contracts}

    @classmethod
    def from_dict(
        cls, value: Any, *, truth_registry: BusinessTruthResolver
    ) -> CapabilityEvidenceRegistry:
        if not callable(getattr(truth_registry, "require", None)) or not callable(
            getattr(truth_registry, "owner_ref", None)
        ):
            raise CapabilityEvidenceError(
                "truth_registry must implement the C-02 truth resolver"
            )
        try:
            correlations = truth_registry.correlations
        except AttributeError as exc:
            raise CapabilityEvidenceError(
                "truth_registry must expose C-02 correlations"
            ) from exc
        if type(correlations) is not dict:
            raise CapabilityEvidenceError(
                "truth_registry correlations must be an exact mapping"
            )
        row = _exact_object(
            value,
            label="capability evidence registry",
            keys=frozenset({"capabilities", "evidence_contracts"}),
        )
        capability_rows = row["capabilities"]
        if type(capability_rows) is not list or not capability_rows:
            raise CapabilityEvidenceError("capabilities must be a non-empty list")
        capabilities = tuple(
            CapabilityDefinition.from_dict(item, label=f"capabilities[{index}]")
            for index, item in enumerate(capability_rows)
        )
        capability_ids = tuple(item.capability_id for item in capabilities)
        if capability_ids != tuple(sorted(set(capability_ids))):
            raise CapabilityEvidenceError(
                "capabilities must be unique and canonically ordered"
            )
        capability_map = {item.capability_id: item for item in capabilities}

        evidence_rows = row["evidence_contracts"]
        if type(evidence_rows) is not list:
            raise CapabilityEvidenceError("evidence_contracts must be a list")
        evidence_contracts = tuple(
            cls._parse_evidence_contract(
                item,
                label=f"evidence_contracts[{index}]",
                capabilities=capability_map,
                truth_registry=truth_registry,
            )
            for index, item in enumerate(evidence_rows)
        )
        return cls(capabilities, evidence_contracts)

    @staticmethod
    def _parse_evidence_contract(
        value: Any,
        *,
        label: str,
        capabilities: dict[str, CapabilityDefinition],
        truth_registry: BusinessTruthResolver,
    ) -> EvidenceContract:
        row = _exact_object(
            value,
            label=label,
            keys=frozenset({"capability_id", "correlations", "evidence_id", "sources"}),
        )
        capability_id = _qualified(row["capability_id"], label=f"{label}.capability_id")
        try:
            definition = capabilities[capability_id]
        except KeyError as exc:
            raise CapabilityEvidenceError(
                f"{label} references unknown capability: {capability_id}"
            ) from exc
        source_rows = row["sources"]
        if type(source_rows) is not list or not source_rows:
            raise CapabilityEvidenceError(f"{label}.sources must be a non-empty list")
        sources = tuple(
            _resolve_evidence_source(
                item,
                label=f"{label}.sources[{index}]",
                truth_registry=truth_registry,
            )
            for index, item in enumerate(source_rows)
        )
        truth_refs = tuple(source.truth_ref for source in sources)
        if truth_refs != tuple(sorted(set(truth_refs))):
            raise CapabilityEvidenceError(
                f"{label}.sources must be unique and canonically ordered"
            )
        if not any(source.lifecycle_states for source in sources):
            raise CapabilityEvidenceError(
                f"{label} requires at least one lifecycle-backed completion source"
            )
        if not any(source.realization_field is not None for source in sources):
            raise CapabilityEvidenceError(
                f"{label} requires a canonical realization tag field"
            )

        correlation_refs = _canonical_string_list(
            row["correlations"],
            label=f"{label}.correlations",
            qualified=True,
            allow_empty=True,
        )
        correlations = _resolve_correlations(
            correlation_refs,
            sources=sources,
            label=label,
            truth_registry=truth_registry,
        )
        return EvidenceContract(
            evidence_id=_qualified(row["evidence_id"], label=f"{label}.evidence_id"),
            definition=definition,
            sources=sources,
            correlations=correlations,
        )

    @property
    def capabilities(self) -> dict[str, CapabilityDefinition]:
        return dict(self._capabilities)

    @property
    def evidence_contracts(self) -> dict[str, EvidenceContract]:
        return dict(self._evidence_contracts)

    def require_capability_ref(self, capability_id: str) -> CapabilityDefinition:
        _qualified(capability_id, label="capability reference")
        try:
            return self._capabilities[capability_id]
        except KeyError as exc:
            raise CapabilityEvidenceError(
                f"unknown capability reference: {capability_id}"
            ) from exc

    def require_evidence(self, evidence_id: str) -> EvidenceContract:
        _qualified(evidence_id, label="evidence reference")
        try:
            return self._evidence_contracts[evidence_id]
        except KeyError as exc:
            raise CapabilityEvidenceError(
                f"unknown evidence reference: {evidence_id}"
            ) from exc

    def evidence_for(self, capability_id: str) -> tuple[EvidenceContract, ...]:
        definition = self.require_capability_ref(capability_id)
        return tuple(
            row
            for row in self._evidence_contracts.values()
            if row.definition == definition
        )

    def parse_realization_tag(self, value: Any) -> CapabilityRealizationTag:
        row = _exact_object(
            value,
            label="capability realization tag",
            keys=frozenset({"capability_id", "measure", "qualifiers"}),
        )
        definition = self.require_capability_ref(row["capability_id"])
        return CapabilityRealizationTag(
            definition=definition,
            measure=CapabilityMeasure.from_dict(
                row["measure"], label="capability realization tag.measure"
            ),
            qualifiers=_validate_qualifier_values(
                definition,
                row["qualifiers"],
                label="capability realization tag.qualifiers",
                require_all=True,
            ),
        )

    def parse_realization_set(self, value: Any) -> CapabilityRealizationSet:
        if type(value) is not list:
            raise CapabilityEvidenceError(
                "capability realization set must be a canonical list"
            )
        return CapabilityRealizationSet(
            tuple(self.parse_realization_tag(item) for item in value)
        )

    def validate_realization_set(self, value: Any) -> None:
        """Validate a canonical set of closed, typed realization objects."""
        if type(value) is not list:
            raise CapabilityEvidenceError("capability realization set must be a list")
        tags = tuple(self.parse_realization_tag(item) for item in value)
        normalized = [tag.to_dict() for tag in tags]
        keys = tuple(
            json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for item in normalized
        )
        if keys != tuple(sorted(set(keys))):
            raise CapabilityEvidenceError(
                "capability realization set must be unique and canonically ordered"
            )
        if value != normalized:
            raise CapabilityEvidenceError(
                "capability realization set is not in canonical current format"
            )

    def parse_objective_requirement(self, value: Any) -> ObjectiveRequirement:
        row = _exact_object(
            value,
            label="objective requirement",
            keys=frozenset({"expression", "requirement_id"}),
        )
        return ObjectiveRequirement(
            requirement_id=row["requirement_id"],
            expression=self._parse_objective_expression(
                row["expression"], label="objective requirement.expression", depth=0
            ),
        )

    def _parse_objective_expression(
        self, value: Any, *, label: str, depth: int
    ) -> ObjectiveExpression:
        if depth >= _MAX_OBJECTIVE_DEPTH:
            raise CapabilityEvidenceError("objective expression is too deeply nested")
        if type(value) is not dict or len(value) != 1:
            raise CapabilityEvidenceError(
                f"{label} must contain exactly one closed expression operator"
            )
        if "capability" in value:
            row = _exact_object(
                value["capability"],
                label=f"{label}.capability",
                keys=frozenset({"capability_id", "minimum", "qualifiers"}),
            )
            definition = self.require_capability_ref(row["capability_id"])
            return CapabilityRequirement(
                definition=definition,
                minimum=CapabilityMeasure.from_dict(
                    row["minimum"], label=f"{label}.capability.minimum"
                ),
                qualifiers=_validate_qualifier_values(
                    definition,
                    row["qualifiers"],
                    label=f"{label}.capability.qualifiers",
                    require_all=False,
                ),
            )
        if "all_of" in value:
            expression_type: type[ObjectiveExpression] = AllOfRequirement
            child_rows = value["all_of"]
            operator = "all_of"
        elif "any_of" in value:
            expression_type = AnyOfRequirement
            child_rows = value["any_of"]
            operator = "any_of"
        else:
            raise CapabilityEvidenceError(f"{label} uses an unknown operator")
        if type(child_rows) is not list or len(child_rows) < 2:
            raise CapabilityEvidenceError(
                f"{label}.{operator} must be a list with at least two children"
            )
        children = tuple(
            self._parse_objective_expression(
                child,
                label=f"{label}.{operator}[{index}]",
                depth=depth + 1,
            )
            for index, child in enumerate(child_rows)
        )
        return expression_type(children)

    def compiled_projection(self) -> dict[str, Any]:
        """Return a lockable projection with C-02-derived evidence owners."""
        return {
            "capabilities": [row.to_dict() for row in self._capabilities.values()],
            "evidence_contracts": [
                row.to_compiled_dict() for row in self._evidence_contracts.values()
            ],
        }


def _resolve_evidence_source(
    value: Any,
    *,
    label: str,
    truth_registry: BusinessTruthResolver,
) -> ResolvedEvidenceSource:
    row = _exact_object(
        value,
        label=label,
        keys=frozenset(
            {
                "lifecycle_states",
                "provenance",
                "realization_field",
                "required_fields",
                "truth_ref",
            }
        ),
    )
    truth_ref = _qualified(row["truth_ref"], label=f"{label}.truth_ref")
    try:
        record = truth_registry.require(truth_ref)
        owner_ref = truth_registry.owner_ref(truth_ref)
    except BusinessTruthError as exc:
        raise CapabilityEvidenceError(f"{label}: {exc}") from exc
    required_fields = _canonical_string_list(
        row["required_fields"], label=f"{label}.required_fields"
    )
    unknown_fields = set(required_fields) - set(record.fields)
    if unknown_fields:
        raise CapabilityEvidenceError(
            f"{label}.required_fields contains unknown canonical fields: "
            f"{sorted(unknown_fields)}"
        )
    if record.id_field not in required_fields:
        raise CapabilityEvidenceError(
            f"{label}.required_fields must contain canonical id field {record.id_field}"
        )

    lifecycle_states = _canonical_string_list(
        row["lifecycle_states"],
        label=f"{label}.lifecycle_states",
        allow_empty=True,
    )
    lifecycle = record.lifecycle
    if lifecycle.state_field:
        if not lifecycle_states:
            raise CapabilityEvidenceError(
                f"{label} must declare accepted canonical lifecycle states"
            )
        unknown_states = set(lifecycle_states) - set(lifecycle.states)
        if set(lifecycle_states) <= set(lifecycle.initial_states) and not (
            set(lifecycle_states) & set(lifecycle.terminal_states)
        ):
            raise CapabilityEvidenceError(
                f"{label} cannot treat only nonterminal initial states as completion"
            )
        if unknown_states:
            raise CapabilityEvidenceError(
                f"{label}.lifecycle_states contains unknown states: "
                f"{sorted(unknown_states)}"
            )
        if lifecycle.state_field not in required_fields:
            raise CapabilityEvidenceError(
                f"{label}.required_fields must contain lifecycle state field "
                f"{lifecycle.state_field}"
            )
    elif lifecycle_states:
        raise CapabilityEvidenceError(
            f"{label} cannot declare lifecycle states for stateless truth"
        )

    realization_field = row["realization_field"]
    realization_contract: str | None = None
    if realization_field is not None:
        realization_field = _identifier(
            realization_field, label=f"{label}.realization_field"
        )
        if realization_field not in record.fields:
            raise CapabilityEvidenceError(
                f"{label}.realization_field is not a canonical truth field"
            )
        if realization_field not in required_fields:
            raise CapabilityEvidenceError(
                f"{label}.required_fields must contain realization_field"
            )
        field_contract = record.field_contract(realization_field)
        if (
            field_contract.kind != "typed_extension"
            or field_contract.contract_id != CAPABILITY_REALIZATION_SET_CONTRACT
        ):
            raise CapabilityEvidenceError(
                f"{label}.realization_field must be a typed extension using "
                f"{CAPABILITY_REALIZATION_SET_CONTRACT}"
            )
        realization_contract = field_contract.contract_id
    return ResolvedEvidenceSource(
        truth_ref=truth_ref,
        owner_ref=owner_ref,
        record=record,
        required_fields=required_fields,
        lifecycle_states=lifecycle_states,
        realization_field=realization_field,
        realization_contract=realization_contract,
        provenance=ProvenanceRequirement.from_dict(
            row["provenance"], label=f"{label}.provenance"
        ),
    )


def _resolve_correlations(
    correlation_refs: tuple[str, ...],
    *,
    sources: tuple[ResolvedEvidenceSource, ...],
    label: str,
    truth_registry: BusinessTruthResolver,
) -> tuple[BusinessCorrelationContract, ...]:
    truth_refs = {source.truth_ref for source in sources}
    selected_fields = {
        source.truth_ref: set(source.required_fields) for source in sources
    }
    known = truth_registry.correlations
    correlations: list[BusinessCorrelationContract] = []
    adjacency = {truth_ref: set() for truth_ref in truth_refs}
    for correlation_ref in correlation_refs:
        try:
            correlation = known[correlation_ref]
        except KeyError as exc:
            raise CapabilityEvidenceError(
                f"{label} references unknown C-02 correlation: {correlation_ref}"
            ) from exc
        endpoints = {correlation.source_record, correlation.target_record}
        if not endpoints <= truth_refs:
            raise CapabilityEvidenceError(
                f"{label} correlation {correlation_ref} leaves its evidence sources"
            )
        if correlation.source_field not in selected_fields[correlation.source_record]:
            raise CapabilityEvidenceError(
                f"{label} omits correlation source field {correlation.source_field}"
            )
        if correlation.target_field not in selected_fields[correlation.target_record]:
            raise CapabilityEvidenceError(
                f"{label} omits correlation target field {correlation.target_field}"
            )
        adjacency[correlation.source_record].add(correlation.target_record)
        adjacency[correlation.target_record].add(correlation.source_record)
        correlations.append(correlation)

    if len(sources) == 1:
        if correlations:
            raise CapabilityEvidenceError(
                f"{label} single-source evidence cannot declare correlations"
            )
    elif not correlations:
        raise CapabilityEvidenceError(
            f"{label} multi-source evidence requires C-02 correlations"
        )
    else:
        reached = {sources[0].truth_ref}
        frontier = [sources[0].truth_ref]
        while frontier:
            current = frontier.pop()
            for target in adjacency[current] - reached:
                reached.add(target)
                frontier.append(target)
        if reached != truth_refs:
            raise CapabilityEvidenceError(
                f"{label} C-02 correlations do not connect all evidence sources"
            )
    return tuple(correlations)


def foundation_capability_declaration() -> dict[str, Any]:
    """Return the reusable first-batch taxonomy without asserting evidence."""

    def boolean_qualifier(key: str) -> dict[str, Any]:
        return {
            "key": key,
            "value_kind": "boolean",
            "required": True,
            "allowed_values": [],
        }

    def enum_qualifier(key: str, values: list[str]) -> dict[str, Any]:
        return {
            "key": key,
            "value_kind": "enum",
            "required": True,
            "allowed_values": values,
        }

    def enum_set_qualifier(key: str, values: list[str]) -> dict[str, Any]:
        return {
            "key": key,
            "value_kind": "enum_set",
            "required": True,
            "allowed_values": values,
        }

    def definition(
        capability_id: str,
        result_kind: str,
        subject_kind: str,
        resource_kind: str,
        unit: str,
        aggregation: str,
        qualifiers: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "capability_id": capability_id,
            "result_kind": result_kind,
            "subject_kind": subject_kind,
            "resource_kind": resource_kind,
            "measure": {"unit": unit, "aggregation": aggregation},
            "qualifiers": qualifiers,
        }

    def diet_qualifiers() -> list[dict[str, Any]]:
        return [
            boolean_qualifier("light_diet"),
            boolean_qualifier("postoperative_compatible"),
        ]

    capabilities = [
        definition(
            "artifact.text.delivery",
            "delivery",
            "person",
            "artifact",
            "artifact",
            "count",
            [enum_qualifier("artifact_kind", ["final_handoff", "report"])],
        ),
        definition(
            "care.home_visit",
            "completion",
            "person",
            "service",
            "minute",
            "sum",
            [
                enum_set_qualifier(
                    "service_components",
                    [
                        "meal_support",
                        "medication_support",
                        "mobility_support",
                        "personal_care",
                    ],
                ),
                enum_qualifier(
                    "setting",
                    ["home", "residential_care", "temporary_lodging"],
                ),
            ],
        ),
        definition(
            "care.medication_reminder",
            "completion",
            "person",
            "service",
            "service_occurrence",
            "count",
            [enum_qualifier("care_context", ["general", "postoperative"])],
        ),
        definition(
            "care.mobility_assistance",
            "completion",
            "person",
            "service",
            "service_occurrence",
            "count",
            [enum_qualifier("care_context", ["general", "postoperative"])],
        ),
        definition(
            "medical.followup",
            "confirmation",
            "person",
            "appointment",
            "appointment",
            "count",
            [
                enum_qualifier(
                    "specialty",
                    ["cardiology", "general_practice", "orthopedic", "rehabilitation"],
                )
            ],
        ),
        definition(
            "notification.message.delivery",
            "delivery",
            "person",
            "message",
            "message",
            "count",
            [enum_qualifier("channel", ["email", "in_app", "sms"])],
        ),
        definition(
            "nutrition.food.staple",
            "coverage",
            "household",
            "food",
            "serving",
            "sum",
            diet_qualifiers(),
        ),
        definition(
            "nutrition.food.vegetable",
            "coverage",
            "household",
            "food",
            "serving",
            "sum",
            diet_qualifiers(),
        ),
        definition(
            "nutrition.meal.ready_to_eat",
            "coverage",
            "household",
            "food",
            "serving",
            "sum",
            diet_qualifiers(),
        ),
        definition(
            "payment.settlement",
            "settlement",
            "person",
            "payment",
            "cent",
            "sum",
            [enum_qualifier("direction", ["charge", "refund"])],
        ),
        definition(
            "procurement.goods.acquire",
            "completion",
            "household",
            "goods",
            "item",
            "sum",
            [
                enum_qualifier(
                    "category", ["general", "grocery", "meal", "medical_supply"]
                )
            ],
        ),
    ]
    return {"capabilities": capabilities, "evidence_contracts": []}
