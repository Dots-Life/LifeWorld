"""Regional pressure model driven only by committed hazard observations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from ..core.causality import (
    CausalContractError,
    CausalDerivation,
    DerivedCausalSource,
    DerivedCausalSourceRegistry,
    RealizedCausalLedger,
)
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, WorldEvents


REGIONAL_IMPACT_PROFILE_SCHEMA_ID = "lifeworld.regional-impact-profile"
REGIONAL_IMPACT_SOURCE_REF = "source:regional-impact-model"
REGIONAL_IMPACT_PROCESS_REF = "process:regional-impact"
REGIONAL_IMPACT_PRODUCER_SYSTEM = "regional-impact"

_COMPONENT_EVENT_FIELDS = {
    "logistics_throughput": (
        SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
        "throughput_ratio",
    ),
    "mobility_capacity": (
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        "capacity_ratio",
    ),
    "workforce_attendance_pressure": (
        SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
        "attendance_pressure_ratio",
    ),
}
_DERIVED_EVENT_TYPES = tuple(
    sorted(event_type for event_type, _ in _COMPONENT_EVENT_FIELDS.values())
)
# The closed set of regional components consumers may name in a driver read.
REGIONAL_DRIVER_COMPONENTS = frozenset(_COMPONENT_EVENT_FIELDS)


def regional_driver_component(event_type: str) -> tuple[str, str]:
    """Resolve one registered regional driver to its component/value field."""
    for component, descriptor in _COMPONENT_EVENT_FIELDS.items():
        if descriptor[0] == event_type:
            return component, descriptor[1]
    raise CausalContractError(f"unsupported regional driver event_type: {event_type!r}")


_REF = re.compile(r"^[a-z][a-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9._-]*)+$")


def _closed(
    value: Any,
    *,
    fields: tuple[str, ...],
    context: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CausalContractError(f"{context} must be an object")
    if any(not isinstance(key, str) for key in value):
        raise CausalContractError(f"{context} field names must be strings")
    missing = sorted(set(fields) - set(value))
    if missing:
        raise CausalContractError(
            f"{context} missing required fields: {', '.join(missing)}"
        )
    unknown = sorted(set(value) - set(fields))
    if unknown:
        raise CausalContractError(f"{context} has unknown fields: {', '.join(unknown)}")
    return value


def _number(
    value: Any,
    *,
    field_name: str,
    minimum: float,
    maximum: float,
    minimum_exclusive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CausalContractError(f"{field_name} must be a number")
    result = float(value)
    below = result <= minimum if minimum_exclusive else result < minimum
    if below or result > maximum:
        lower = ">" if minimum_exclusive else ">="
        raise CausalContractError(
            f"{field_name} must be {lower} {minimum} and <= {maximum}"
        )
    return result


def _ref(
    value: Any,
    *,
    field_name: str,
    prefix: str,
) -> str:
    if (
        not isinstance(value, str)
        or not _REF.fullmatch(value)
        or not value.startswith(prefix)
    ):
        raise CausalContractError(
            f"{field_name} must be an exact {prefix.removesuffix(':')} reference"
        )
    return value


@dataclass(frozen=True)
class RegionalPressureParameters:
    wind_weight: float
    rainfall_weight: float
    maximum_pressure_ratio: float

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
        *,
        component: str,
    ) -> "RegionalPressureParameters":
        row = _closed(
            value,
            fields=(
                "wind_weight",
                "rainfall_weight",
                "maximum_pressure_ratio",
            ),
            context=f"regional impact component {component}",
        )
        wind_weight = _number(
            row["wind_weight"],
            field_name=f"{component}.wind_weight",
            minimum=0.0,
            maximum=1.0,
        )
        rainfall_weight = _number(
            row["rainfall_weight"],
            field_name=f"{component}.rainfall_weight",
            minimum=0.0,
            maximum=1.0,
        )
        if abs(wind_weight + rainfall_weight - 1.0) > 1e-9:
            raise CausalContractError(
                f"{component}: wind_weight + rainfall_weight must equal 1"
            )
        maximum_pressure_ratio = _number(
            row["maximum_pressure_ratio"],
            field_name=f"{component}.maximum_pressure_ratio",
            minimum=0.0,
            maximum=1.0,
        )
        return cls(
            wind_weight,
            rainfall_weight,
            maximum_pressure_ratio,
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "wind_weight": self.wind_weight,
            "rainfall_weight": self.rainfall_weight,
            "maximum_pressure_ratio": self.maximum_pressure_ratio,
        }


@dataclass(frozen=True)
class RegionalImpactProfile:
    """Area-scoped synthetic parameters; this type makes no calibration claim."""

    profile_ref: str
    area: str
    calibration_status: str
    weekday_scope: str
    wind_speed_unit: str
    rainfall_rate_unit: str
    output_unit: str
    wind_reference_mps: float
    rainfall_reference_mm_per_hour: float
    components: dict[str, RegionalPressureParameters]

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
    ) -> "RegionalImpactProfile":
        fields = (
            "schema_id",
            "profile_ref",
            "area",
            "calibration_status",
            "weekday_scope",
            "wind_speed_unit",
            "rainfall_rate_unit",
            "output_unit",
            "wind_reference_mps",
            "rainfall_reference_mm_per_hour",
            "components",
        )
        row = _closed(
            value,
            fields=fields,
            context="regional impact profile",
        )
        if row["schema_id"] != REGIONAL_IMPACT_PROFILE_SCHEMA_ID:
            raise CausalContractError(
                "regional impact profile schema_id must be "
                f"{REGIONAL_IMPACT_PROFILE_SCHEMA_ID}"
            )
        profile_ref = _ref(
            row["profile_ref"],
            field_name="profile_ref",
            prefix="regional-impact-profile:",
        )
        area = _ref(
            row["area"],
            field_name="area",
            prefix="area:",
        )
        calibration_status = row["calibration_status"]
        if calibration_status not in {
            "synthetic_assumption",
            "uncalibrated",
        }:
            raise CausalContractError(
                "calibration_status must be synthetic_assumption or uncalibrated"
            )
        if row["weekday_scope"] != "all_days":
            raise CausalContractError(
                "weekday_scope must be all_days for regional hazard pressure"
            )
        if row["wind_speed_unit"] != "m/s":
            raise CausalContractError("wind_speed_unit must be m/s")
        if row["rainfall_rate_unit"] != "mm/hour":
            raise CausalContractError("rainfall_rate_unit must be mm/hour")
        if row["output_unit"] != "ratio":
            raise CausalContractError("output_unit must be ratio")
        wind_reference = _number(
            row["wind_reference_mps"],
            field_name="wind_reference_mps",
            minimum=0.0,
            maximum=150.0,
            minimum_exclusive=True,
        )
        rainfall_reference = _number(
            row["rainfall_reference_mm_per_hour"],
            field_name="rainfall_reference_mm_per_hour",
            minimum=0.0,
            maximum=500.0,
            minimum_exclusive=True,
        )
        component_rows = _closed(
            row["components"],
            fields=tuple(sorted(_COMPONENT_EVENT_FIELDS)),
            context="regional impact components",
        )
        components = {
            component: RegionalPressureParameters.from_mapping(
                component_rows[component],
                component=component,
            )
            for component in sorted(_COMPONENT_EVENT_FIELDS)
        }
        return cls(
            profile_ref=profile_ref,
            area=area,
            calibration_status=calibration_status,
            weekday_scope="all_days",
            wind_speed_unit="m/s",
            rainfall_rate_unit="mm/hour",
            output_unit="ratio",
            wind_reference_mps=wind_reference,
            rainfall_reference_mm_per_hour=rainfall_reference,
            components=components,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_id": REGIONAL_IMPACT_PROFILE_SCHEMA_ID,
            "profile_ref": self.profile_ref,
            "area": self.area,
            "calibration_status": self.calibration_status,
            "weekday_scope": self.weekday_scope,
            "wind_speed_unit": self.wind_speed_unit,
            "rainfall_rate_unit": self.rainfall_rate_unit,
            "output_unit": self.output_unit,
            "wind_reference_mps": self.wind_reference_mps,
            "rainfall_reference_mm_per_hour": (self.rainfall_reference_mm_per_hour),
            "components": {
                component: parameters.as_dict()
                for component, parameters in self.components.items()
            },
        }

    def model_card(self) -> dict[str, Any]:
        return {
            "profile_ref": self.profile_ref,
            "calibration_status": self.calibration_status,
            "calibration_claim": False,
            "area": self.area,
            "weekday_scope": self.weekday_scope,
            "exogenous_drivers": (
                "rainfall_mm_per_hour",
                "wind_speed_mps",
            ),
            "outputs": tuple(sorted(_COMPONENT_EVENT_FIELDS)),
            "excluded_interpretations": (
                "actual organization staffing",
                "actual inventory",
                "business recovery status",
            ),
        }


@dataclass(frozen=True)
class RegionalImpactLayers:
    """Explicit ablation switches; meso consumption requires macro drivers."""

    macro_enabled: bool
    meso_enabled: bool

    def __post_init__(self) -> None:
        if not isinstance(self.macro_enabled, bool) or not isinstance(
            self.meso_enabled, bool
        ):
            raise CausalContractError("regional impact layer switches must be booleans")
        if self.meso_enabled and not self.macro_enabled:
            raise CausalContractError("meso regional impact requires macro drivers")


class RegionalDriverOwner(Protocol):
    """A mesoscopic domain owner consuming committed regional drivers."""

    owner_ref: str
    regional_driver_event_types: tuple[str, ...]

    def apply_regional_drivers(
        self,
        events: tuple[Event, ...],
    ) -> tuple[Mapping[str, Any], ...]: ...


def register_regional_impact_source(
    registry: DerivedCausalSourceRegistry,
) -> None:
    """Register engine-owned authority for regional pressure outputs."""
    registry.register(
        DerivedCausalSource.create(
            source_ref=REGIONAL_IMPACT_SOURCE_REF,
            producer_system=REGIONAL_IMPACT_PRODUCER_SYSTEM,
            producer_process_ref=REGIONAL_IMPACT_PROCESS_REF,
            event_types=_DERIVED_EVENT_TYPES,
        )
    )


def derive_regional_pressure_events(
    observation: Event,
    *,
    ledger: RealizedCausalLedger,
    profile: RegionalImpactProfile,
) -> tuple[Event, ...]:
    """Derive regional indexes; never mutate concrete domain state."""
    if observation.type != WorldEvents.HAZARD_OBSERVATION_RECORDED:
        raise CausalContractError("regional impact requires HazardObservationRecorded")
    if not observation.event_id:
        raise CausalContractError("regional impact requires a committed observation")
    provenance = observation.causal_provenance()
    if provenance is None:
        raise CausalContractError(
            "regional impact observation requires causal provenance"
        )
    parent = ledger.require(observation.causal_node_ref)
    if (
        parent.event_id != observation.event_id
        or parent.origin_kind != "authored_exogenous"
    ):
        raise CausalContractError(
            "regional impact observation is not the realized authored parent"
        )
    payload = observation.payload
    if payload.get("area") != profile.area:
        raise CausalContractError(
            "regional impact profile area does not match observation"
        )
    wind_speed = _number(
        payload.get("wind_speed_mps"),
        field_name="wind_speed_mps",
        minimum=0.0,
        maximum=150.0,
    )
    rainfall_rate = _number(
        payload.get("rainfall_mm_per_hour"),
        field_name="rainfall_mm_per_hour",
        minimum=0.0,
        maximum=500.0,
    )
    observation_ref = _ref(
        payload.get("observation_ref"),
        field_name="observation_ref",
        prefix="observation:",
    )
    wind_load = min(1.0, wind_speed / profile.wind_reference_mps)
    rainfall_load = min(
        1.0,
        rainfall_rate / profile.rainfall_reference_mm_per_hour,
    )
    input_refs = tuple(sorted((observation_ref, profile.profile_ref)))

    results: list[Event] = []
    for component in sorted(_COMPONENT_EVENT_FIELDS):
        event_type, value_field = _COMPONENT_EVENT_FIELDS[component]
        parameters = profile.components[component]
        raw_pressure = parameters.maximum_pressure_ratio * (
            parameters.wind_weight * wind_load
            + parameters.rainfall_weight * rainfall_load
        )
        pressure = min(
            parameters.maximum_pressure_ratio,
            max(0.0, raw_pressure),
        )
        value = (
            pressure if component == "workforce_attendance_pressure" else 1.0 - pressure
        )
        derivation = CausalDerivation.from_mapping(
            {
                "producer_process_ref": REGIONAL_IMPACT_PROCESS_REF,
                "tick": observation.seq,
                "input_refs": list(input_refs),
                "event_type": event_type,
                "output_discriminator": component,
            }
        )
        envelope = ledger.derive_child(
            (observation.causal_node_ref,),
            source_ref=REGIONAL_IMPACT_SOURCE_REF,
            derivation=derivation,
        )
        results.append(
            Event(
                event_type,
                {
                    "area": profile.area,
                    value_field: round(value, 9),
                    "unit": profile.output_unit,
                    "profile_ref": profile.profile_ref,
                    "driver_observation_refs": [observation_ref],
                    "inputs": {
                        "rainfall_load_ratio": round(
                            rainfall_load,
                            9,
                        ),
                        "rainfall_mm_per_hour": rainfall_rate,
                        "wind_load_ratio": round(wind_load, 9),
                        "wind_speed_mps": wind_speed,
                    },
                    "causal_derivation": derivation.as_dict(),
                    **envelope.as_dict(),
                },
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        )
    return tuple(results)


def derive_regional_drivers_for_layers(
    observation: Event,
    *,
    ledger: RealizedCausalLedger,
    profile: RegionalImpactProfile,
    layers: RegionalImpactLayers,
) -> tuple[Event, ...]:
    """Run only the enabled macro layer; never mutate meso or micro state."""
    if not isinstance(layers, RegionalImpactLayers):
        raise CausalContractError("layers must be RegionalImpactLayers")
    if not layers.macro_enabled:
        return ()
    return derive_regional_pressure_events(
        observation,
        ledger=ledger,
        profile=profile,
    )


def dispatch_regional_drivers_if_enabled(
    events: tuple[Event, ...],
    *,
    layers: RegionalImpactLayers,
    owner: RegionalDriverOwner | None,
) -> tuple[Mapping[str, Any], ...]:
    """Let only an explicit meso owner consume committed regional drivers."""
    if not isinstance(layers, RegionalImpactLayers):
        raise CausalContractError("layers must be RegionalImpactLayers")
    if not layers.meso_enabled:
        return ()
    if owner is None:
        raise CausalContractError(
            "enabled meso regional impact requires a registered domain owner"
        )
    owner_ref = getattr(owner, "owner_ref", None)
    if (
        not isinstance(owner_ref, str)
        or not owner_ref.startswith("meso-owner:")
        or not _REF.fullmatch(owner_ref)
    ):
        raise CausalContractError(
            "regional driver owner_ref must be an exact meso-owner reference"
        )
    accepted = getattr(owner, "regional_driver_event_types", None)
    if (
        not isinstance(accepted, tuple)
        or not accepted
        or accepted != tuple(sorted(set(accepted)))
        or not set(accepted) <= set(_DERIVED_EVENT_TYPES)
    ):
        raise CausalContractError(
            f"{owner_ref}: regional_driver_event_types must be a canonical "
            "subset of registered regional driver types"
        )
    if not isinstance(events, tuple) or not events:
        raise CausalContractError(
            f"{owner_ref}: committed regional driver events are required"
        )
    for event in events:
        if event.type not in accepted:
            raise CausalContractError(
                f"{owner_ref}: event type {event.type!r} is not accepted"
            )
        if (
            not event.event_id
            or event.causal_provenance() is None
            or event.causal_derivation is None
        ):
            raise CausalContractError(
                f"{owner_ref}: meso owner requires committed realized drivers"
            )
    receipts = owner.apply_regional_drivers(events)
    if not isinstance(receipts, tuple) or any(
        not isinstance(receipt, Mapping) for receipt in receipts
    ):
        raise CausalContractError(
            f"{owner_ref}: owner receipts must be a tuple of objects"
        )
    return receipts
