"""Closed, domain-neutral Task scenario premises and compiler routing.

A Task describes ordinary-life facts, plans, commitments, and external
situations. It cannot describe Event occurrences, process timing, or derived
world state. Engine-owned domain compilers turn the premise into external
driver graphs using world data and a locked seed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Protocol

from ..core.causality import CausalContractError


SCENARIO_PREMISE_SCHEMA_ID = "lifeworld.scenario-premise"

_ELEMENT_TYPES_BY_KIND = {
    "plan": frozenset({"planned_activity"}),
    "external_situation": frozenset({"profiled_external_situation", "storm_forecast"}),
}
_DRIVER_ELEMENT_TYPES = frozenset(
    {
        "profiled_external_situation",
        "storm_forecast",
    }
)
_EXACT_FORBIDDEN_TASK_FIELDS = frozenset(
    {
        "after_sec",
        "at_sec",
        "delay",
        "delay_sec",
        "event_type",
        "maximum_sec",
        "minimum_sec",
        "payload",
        "probability_per_interval",
        "repeat",
        "start_sec",
    }
)
_FORBIDDEN_DERIVED_TOKENS = (
    "business_status",
    "capacity",
    "inventory",
    "lane_blockage",
    "labor",
    "progress_ratio",
    "rainfall",
    "recovered",
    "recovery_status",
    "restored",
    "throughput",
    "wind_speed",
    "workforce",
)
_QUALIFIED_REF = re.compile(r"^[a-z][a-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9._-]*)+$")


class ScenarioPremiseError(CausalContractError):
    """A Task scenario premise or domain compiler registration is invalid."""


def _closed(
    value: Any,
    *,
    required: tuple[str, ...],
    context: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ScenarioPremiseError(f"{context} must be an object")
    if any(not isinstance(key, str) for key in value):
        raise ScenarioPremiseError(f"{context} field names must be strings")
    missing = sorted(set(required) - set(value))
    if missing:
        raise ScenarioPremiseError(
            f"{context} missing required fields: {', '.join(missing)}"
        )
    unknown = sorted(set(value) - set(required))
    if unknown:
        raise ScenarioPremiseError(
            f"{context} has unknown fields: {', '.join(unknown)}"
        )
    return value


def _reject_low_level_authoring(
    value: Any,
    *,
    path: str = "scenario_premise",
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ScenarioPremiseError(
                    f"{path}: premise field names must be strings"
                )
            normalized = key.strip().lower()
            if normalized in _EXACT_FORBIDDEN_TASK_FIELDS or any(
                token in normalized for token in _FORBIDDEN_DERIVED_TOKENS
            ):
                raise ScenarioPremiseError(
                    f"{path}.{key}: low-level event/process/derived-state "
                    "authoring is forbidden in a Task scenario premise"
                )
            _reject_low_level_authoring(item, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_low_level_authoring(item, path=f"{path}[{index}]")


def _ref(value: Any, *, field_name: str, prefix: str | None = None) -> str:
    if not isinstance(value, str) or not _QUALIFIED_REF.fullmatch(value):
        raise ScenarioPremiseError(f"{field_name} must be an exact qualified reference")
    if prefix is not None and not value.startswith(prefix):
        raise ScenarioPremiseError(
            f"{field_name} must use the {prefix.removesuffix(':')} namespace"
        )
    return value


def _ref_array(
    value: Any,
    *,
    field_name: str,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or (not allow_empty and not value):
        qualifier = "an array" if allow_empty else "a non-empty array"
        raise ScenarioPremiseError(f"{field_name} must be {qualifier}")
    refs = tuple(_ref(item, field_name=field_name) for item in value)
    if refs != tuple(sorted(set(refs))):
        raise ScenarioPremiseError(
            f"{field_name} must contain unique references in canonical order"
        )
    return refs


def _instant(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ScenarioPremiseError(f"{field_name} must be an exact ISO-8601 timestamp")
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ScenarioPremiseError(
            f"{field_name} must be an ISO-8601 timestamp"
        ) from exc
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ScenarioPremiseError(f"{field_name} must include a timezone")
    return instant


@dataclass(frozen=True)
class PremiseTimeWindow:
    time_window_ref: str
    starts_at: datetime
    ends_at: datetime

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PremiseTimeWindow":
        row = _closed(
            value,
            required=("time_window_ref", "starts_at", "ends_at"),
            context="premise time window",
        )
        time_window_ref = _ref(
            row["time_window_ref"],
            field_name="time_window_ref",
            prefix="time-window:",
        )
        starts_at = _instant(row["starts_at"], field_name="starts_at")
        ends_at = _instant(row["ends_at"], field_name="ends_at")
        if ends_at <= starts_at:
            raise ScenarioPremiseError("premise time window must end after it starts")
        return cls(time_window_ref, starts_at, ends_at)

    @property
    def duration_sec(self) -> int:
        return int((self.ends_at - self.starts_at).total_seconds())

    def as_dict(self) -> dict[str, str]:
        return {
            "time_window_ref": self.time_window_ref,
            "starts_at": self.starts_at.isoformat(),
            "ends_at": self.ends_at.isoformat(),
        }


@dataclass(frozen=True)
class PremiseElement:
    """Base for the closed discriminated premise-element union."""

    element_ref: str
    kind: str
    element_type: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PremiseElement":
        if not isinstance(value, Mapping):
            raise ScenarioPremiseError("premise element must be an object")
        if any(not isinstance(key, str) for key in value):
            raise ScenarioPremiseError("premise element field names must be strings")
        kind = value.get("kind")
        element_type = value.get("type")
        parser = _ELEMENT_PARSERS.get((kind, element_type))
        if parser is None:
            if not isinstance(kind, str) or kind not in _ELEMENT_TYPES_BY_KIND:
                raise ScenarioPremiseError(
                    "premise element kind must be one of "
                    f"{sorted(_ELEMENT_TYPES_BY_KIND)}"
                )
            raise ScenarioPremiseError(
                "premise element type must be one of "
                f"{sorted(_ELEMENT_TYPES_BY_KIND[kind])} for kind {kind!r}"
            )
        return parser(value)

    def as_dict(self) -> dict[str, Any]:
        raise NotImplementedError


def _element_ref(row: Mapping[str, Any]) -> str:
    return _ref(
        row["element_ref"],
        field_name="element_ref",
        prefix="premise-element:",
    )


@dataclass(frozen=True)
class PlannedActivity(PremiseElement):
    capability_ref: str
    participant_refs: tuple[str, ...]
    place_refs: tuple[str, ...]
    time_window_ref: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PlannedActivity":
        row = _closed(
            value,
            required=(
                "element_ref",
                "kind",
                "type",
                "capability_ref",
                "participant_refs",
                "place_refs",
                "time_window_ref",
            ),
            context="planned activity premise",
        )
        return cls(
            _element_ref(row),
            "plan",
            "planned_activity",
            _ref(
                row["capability_ref"],
                field_name="capability_ref",
                prefix="capability:",
            ),
            _ref_array(row["participant_refs"], field_name="participant_refs"),
            _ref_array(row["place_refs"], field_name="place_refs"),
            _ref(
                row["time_window_ref"],
                field_name="time_window_ref",
                prefix="time-window:",
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "element_ref": self.element_ref,
            "kind": self.kind,
            "type": self.element_type,
            "capability_ref": self.capability_ref,
            "participant_refs": list(self.participant_refs),
            "place_refs": list(self.place_refs),
            "time_window_ref": self.time_window_ref,
        }


@dataclass(frozen=True)
class ProfiledExternalSituation(PremiseElement):
    place_refs: tuple[str, ...]
    time_window_ref: str
    profile_ref: str

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
    ) -> "ProfiledExternalSituation":
        row = _closed(
            value,
            required=(
                "element_ref",
                "kind",
                "type",
                "place_refs",
                "time_window_ref",
                "profile_ref",
            ),
            context="profiled external situation premise",
        )
        element_type = row["type"]
        if element_type not in _ELEMENT_TYPES_BY_KIND["external_situation"]:
            raise ScenarioPremiseError(
                "external situation type must be one of "
                f"{sorted(_ELEMENT_TYPES_BY_KIND['external_situation'])}"
            )
        return cls(
            _element_ref(row),
            "external_situation",
            element_type,
            _ref_array(row["place_refs"], field_name="place_refs"),
            _ref(
                row["time_window_ref"],
                field_name="time_window_ref",
                prefix="time-window:",
            ),
            _ref(
                row["profile_ref"],
                field_name="profile_ref",
                prefix="scenario-profile:",
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "element_ref": self.element_ref,
            "kind": self.kind,
            "type": self.element_type,
            "place_refs": list(self.place_refs),
            "time_window_ref": self.time_window_ref,
            "profile_ref": self.profile_ref,
        }


_ELEMENT_PARSERS = {
    ("plan", "planned_activity"): PlannedActivity.from_mapping,
    (
        "external_situation",
        "profiled_external_situation",
    ): ProfiledExternalSituation.from_mapping,
    ("external_situation"): ProfiledExternalSituation.from_mapping,
    ("external_situation", "storm_forecast"): ProfiledExternalSituation.from_mapping,
}


class ScenarioPremiseReferenceResolver(Protocol):
    """C09/business registries resolve opaque references without copied taxonomies."""

    def require_capability_ref(self, capability_ref: str) -> None: ...

    def require_business_record_ref(self, business_record_ref: str) -> None: ...

    def require_organization_ref(self, organization_ref: str) -> None: ...


@dataclass(frozen=True)
class ScenarioPremise:
    premise_ref: str
    participants: tuple[str, ...]
    places: tuple[str, ...]
    time_windows: tuple[PremiseTimeWindow, ...]
    elements: tuple[PremiseElement, ...]

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ScenarioPremise":
        _reject_low_level_authoring(value)
        row = _closed(
            value,
            required=(
                "schema_id",
                "premise_ref",
                "participants",
                "places",
                "time_windows",
                "elements",
            ),
            context="scenario premise",
        )
        if row["schema_id"] != SCENARIO_PREMISE_SCHEMA_ID:
            raise ScenarioPremiseError(
                f"scenario premise schema_id must be {SCENARIO_PREMISE_SCHEMA_ID}"
            )
        participants = _ref_array(
            row["participants"],
            field_name="participants",
            allow_empty=True,
        )
        places = _ref_array(row["places"], field_name="places")
        if not isinstance(row["time_windows"], list) or not row["time_windows"]:
            raise ScenarioPremiseError("time_windows must be a non-empty array")
        windows = tuple(
            PremiseTimeWindow.from_mapping(item) for item in row["time_windows"]
        )
        window_refs = tuple(item.time_window_ref for item in windows)
        if window_refs != tuple(sorted(set(window_refs))):
            raise ScenarioPremiseError(
                "time_windows must have unique refs in canonical order"
            )
        if not isinstance(row["elements"], list) or not row["elements"]:
            raise ScenarioPremiseError("elements must be a non-empty array")
        elements = tuple(PremiseElement.from_mapping(item) for item in row["elements"])
        element_refs = tuple(item.element_ref for item in elements)
        if element_refs != tuple(sorted(set(element_refs))):
            raise ScenarioPremiseError(
                "elements must have unique refs in canonical order"
            )
        participant_set = set(participants)
        place_set = set(places)
        window_set = set(window_refs)
        for element in elements:
            element_participants = set(getattr(element, "participant_refs", ()))
            if not element_participants <= participant_set:
                raise ScenarioPremiseError(
                    f"{element.element_ref}: unknown participant reference"
                )
            if not set(getattr(element, "place_refs", ())) <= place_set:
                raise ScenarioPremiseError(f"{element.element_ref}: unknown place_refs")
            time_window_ref = getattr(element, "time_window_ref", None)
            if time_window_ref is not None and time_window_ref not in window_set:
                raise ScenarioPremiseError(
                    f"{element.element_ref}: unknown time_window_ref"
                )
        return cls(
            _ref(
                row["premise_ref"],
                field_name="premise_ref",
                prefix="scenario-premise:",
            ),
            participants,
            places,
            windows,
            elements,
        )

    def require_window(self, time_window_ref: str) -> PremiseTimeWindow:
        for window in self.time_windows:
            if window.time_window_ref == time_window_ref:
                return window
        raise ScenarioPremiseError(f"unknown time_window_ref: {time_window_ref}")

    def validate_domain_references(
        self,
        resolver: ScenarioPremiseReferenceResolver,
    ) -> None:
        """Resolve C09/business references through their owning registries."""
        methods = (
            "require_capability_ref",
            "require_business_record_ref",
            "require_organization_ref",
        )
        if any(not callable(getattr(resolver, name, None)) for name in methods):
            raise ScenarioPremiseError(
                "scenario premise reference resolver is incomplete"
            )
        for element in self.elements:
            if isinstance(element, PlannedActivity):
                resolver.require_capability_ref(element.capability_ref)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_id": SCENARIO_PREMISE_SCHEMA_ID,
            "premise_ref": self.premise_ref,
            "participants": list(self.participants),
            "places": list(self.places),
            "time_windows": [item.as_dict() for item in self.time_windows],
            "elements": [item.as_dict() for item in self.elements],
        }


class DomainExternalDriverCompiler(Protocol):
    compiler_ref: str
    element_types: tuple[str, ...]

    def compile(
        self,
        premise: ScenarioPremise,
        elements: tuple[PremiseElement, ...],
        *,
        seed: int,
    ) -> tuple[Mapping[str, Any], ...]: ...


class ExternalDriverCompilerRegistry:
    """Engine-owned routing from high-level premise types to domain compilers."""

    def __init__(self) -> None:
        self._by_element_type: dict[str, DomainExternalDriverCompiler] = {}

    def register(self, compiler: DomainExternalDriverCompiler) -> None:
        compiler_ref = _ref(
            getattr(compiler, "compiler_ref", None),
            field_name="compiler_ref",
            prefix="domain-compiler:",
        )
        element_types = getattr(compiler, "element_types", None)
        if (
            not isinstance(element_types, tuple)
            or not element_types
            or element_types != tuple(sorted(set(element_types)))
        ):
            raise ScenarioPremiseError(
                f"{compiler_ref}: element_types must be a canonical non-empty tuple"
            )
        unknown = sorted(set(element_types) - _DRIVER_ELEMENT_TYPES)
        if unknown:
            raise ScenarioPremiseError(
                f"{compiler_ref}: unknown driver element types: {', '.join(unknown)}"
            )
        if not callable(getattr(compiler, "compile", None)):
            raise ScenarioPremiseError(f"{compiler_ref}: compile must be callable")
        duplicates = sorted(set(element_types) & set(self._by_element_type))
        if duplicates:
            raise ScenarioPremiseError(
                "driver element type already has a compiler: " + ", ".join(duplicates)
            )
        for element_type in element_types:
            self._by_element_type[element_type] = compiler

    def route(
        self,
        premise: ScenarioPremise,
    ) -> tuple[tuple[DomainExternalDriverCompiler, tuple[PremiseElement, ...]], ...]:
        grouped: dict[
            str, tuple[DomainExternalDriverCompiler, list[PremiseElement]]
        ] = {}
        for element in premise.elements:
            if element.element_type not in _DRIVER_ELEMENT_TYPES:
                continue
            compiler = self._by_element_type.get(element.element_type)
            if compiler is None:
                raise ScenarioPremiseError(
                    f"{element.element_ref}: no registered domain compiler for "
                    f"{element.element_type!r}"
                )
            compiler_ref = compiler.compiler_ref
            if compiler_ref not in grouped:
                grouped[compiler_ref] = (compiler, [])
            grouped[compiler_ref][1].append(element)
        if not grouped:
            raise ScenarioPremiseError(
                f"{premise.premise_ref}: premise has no external driver elements"
            )
        return tuple(
            (compiler, tuple(elements))
            for _, (compiler, elements) in sorted(grouped.items())
        )

    def compile_declarations(
        self,
        premise: ScenarioPremise,
        *,
        seed: int,
    ) -> tuple[Mapping[str, Any], ...]:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ScenarioPremiseError("seed must be an integer")
        declarations: list[Mapping[str, Any]] = []
        for compiler, elements in self.route(premise):
            compiled = compiler.compile(premise, elements, seed=seed)
            if not isinstance(compiled, tuple) or not compiled:
                raise ScenarioPremiseError(
                    f"{compiler.compiler_ref}: compiler must return a non-empty tuple"
                )
            if any(not isinstance(item, Mapping) for item in compiled):
                raise ScenarioPremiseError(
                    f"{compiler.compiler_ref}: compiled drivers must be objects"
                )
            declarations.extend(compiled)
        return tuple(declarations)
