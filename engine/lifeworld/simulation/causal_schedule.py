"""Engine-internal compilation and scheduling of external driver plans."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from ..core.causality import (
    CAUSAL_GRAPH_SCHEMA_ID,
    CausalContractError,
    CausalGraph,
    CausalNode,
    ExternalDriverPlanRegistry,
)
from ..core.clock import parse_world_datetime
from ..core.event_contracts import (
    CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
    EventContractRegistry,
)
from ..core.events import CATEGORY_WORLD, Event, WorldEvents
from .processes import ProcessSpec
from .scenario_premise import (
    ExternalDriverCompilerRegistry,
    PremiseElement,
    ProfiledExternalSituation,
    ScenarioPremise,
    ScenarioPremiseError,
    ScenarioPremiseReferenceResolver,
)


STORM_EXTERNAL_DRIVER_PROFILE_SCHEMA_ID = "lifeworld.external-driver.weather-profile"
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]*$")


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


def _exact_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CausalContractError(f"{field_name} must be an integer")
    return value


def _range(
    value: Any,
    *,
    field_name: str,
    integer: bool,
    minimum_floor: float,
    maximum_ceiling: float,
) -> tuple[float, float] | tuple[int, int]:
    row = _closed(
        value,
        required=("minimum", "maximum"),
        context=field_name,
    )
    minimum = row["minimum"]
    maximum = row["maximum"]
    allowed = int if integer else (int, float)
    if (
        isinstance(minimum, bool)
        or not isinstance(minimum, allowed)
        or isinstance(maximum, bool)
        or not isinstance(maximum, allowed)
    ):
        kind = "integers" if integer else "numbers"
        raise ScenarioPremiseError(f"{field_name} bounds must be {kind}")
    if not minimum_floor <= minimum <= maximum <= maximum_ceiling:
        raise ScenarioPremiseError(
            f"{field_name} must satisfy {minimum_floor} <= minimum <= "
            f"maximum <= {maximum_ceiling}"
        )
    if integer:
        return int(minimum), int(maximum)
    return float(minimum), float(maximum)


def _sample_int(
    seed: int,
    *,
    identity: Mapping[str, Any],
    minimum: int,
    maximum: int,
) -> int:
    raw = json.dumps(
        {**identity, "seed": seed},
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    point = int(hashlib.sha256(raw).hexdigest()[:16], 16)
    return minimum + point % (maximum - minimum + 1)


def _sample_float(
    seed: int,
    *,
    identity: Mapping[str, Any],
    minimum: float,
    maximum: float,
) -> float:
    raw = json.dumps(
        {**identity, "seed": seed},
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    point = int(hashlib.sha256(raw).hexdigest()[:16], 16)
    fraction = point / float(0xFFFFFFFFFFFFFFFF)
    return round(minimum + (maximum - minimum) * fraction, 6)


@dataclass(frozen=True)
class StormObservationStage:
    phase: str
    delay_sec_range: tuple[int, int]
    wind_speed_mps_range: tuple[float, float]
    rainfall_mm_per_hour_range: tuple[float, float]

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
    ) -> "StormObservationStage":
        row = _closed(
            value,
            required=(
                "phase",
                "delay_after_previous_sec",
                "wind_speed_mps",
                "rainfall_mm_per_hour",
            ),
            context="storm observation stage",
        )
        phase = row["phase"]
        if not isinstance(phase, str) or not _IDENTIFIER.fullmatch(phase):
            raise ScenarioPremiseError(
                "storm observation phase must be an exact identifier"
            )
        return cls(
            phase,
            _range(
                row["delay_after_previous_sec"],
                field_name=f"{phase}.delay_after_previous_sec",
                integer=True,
                minimum_floor=0,
                maximum_ceiling=86400,
            ),
            _range(
                row["wind_speed_mps"],
                field_name=f"{phase}.wind_speed_mps",
                integer=False,
                minimum_floor=0,
                maximum_ceiling=150,
            ),
            _range(
                row["rainfall_mm_per_hour"],
                field_name=f"{phase}.rainfall_mm_per_hour",
                integer=False,
                minimum_floor=0,
                maximum_ceiling=500,
            ),
        )


@dataclass(frozen=True)
class StormExternalDriverProfile:
    profile_ref: str
    hazard_kind: str
    source_ref: str
    stages: tuple[StormObservationStage, ...]

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
    ) -> "StormExternalDriverProfile":
        row = _closed(
            value,
            required=(
                "schema_id",
                "profile_ref",
                "hazard_kind",
                "source_ref",
                "observation_stages",
            ),
            context="storm external-driver profile",
        )
        if row["schema_id"] != STORM_EXTERNAL_DRIVER_PROFILE_SCHEMA_ID:
            raise ScenarioPremiseError(
                "storm external-driver profile schema_id must be "
                f"{STORM_EXTERNAL_DRIVER_PROFILE_SCHEMA_ID}"
            )
        profile_ref = row["profile_ref"]
        source_ref = row["source_ref"]
        hazard_kind = row["hazard_kind"]
        if not isinstance(profile_ref, str) or not profile_ref.startswith(
            "scenario-profile:"
        ):
            raise ScenarioPremiseError(
                "storm profile_ref must use the scenario-profile namespace"
            )
        if not isinstance(source_ref, str) or not source_ref.startswith("source:"):
            raise ScenarioPremiseError("storm source_ref must use the source namespace")
        if not isinstance(hazard_kind, str) or not _IDENTIFIER.fullmatch(hazard_kind):
            raise ScenarioPremiseError("hazard_kind must be an exact identifier")
        stage_rows = row["observation_stages"]
        if not isinstance(stage_rows, list) or not stage_rows:
            raise ScenarioPremiseError("observation_stages must be a non-empty array")
        stages = tuple(StormObservationStage.from_mapping(item) for item in stage_rows)
        phases = tuple(stage.phase for stage in stages)
        if phases != tuple(sorted(set(phases))):
            raise ScenarioPremiseError(
                "observation stages must have unique phases in canonical order"
            )
        if stages[0].delay_sec_range[0] < 0:
            raise ScenarioPremiseError("initial observation delay cannot be negative")
        if any(stage.delay_sec_range[0] < 1 for stage in stages[1:]):
            raise ScenarioPremiseError("follow-up observation delays must be positive")
        return cls(profile_ref, hazard_kind, source_ref, stages)


class StormExternalDriverCompiler:
    """Weather-domain compiler using engine-owned physical world-data ranges."""

    compiler_ref = "domain-compiler:weather"
    element_types = ("storm_forecast",)

    def __init__(self, profiles: tuple[StormExternalDriverProfile, ...]) -> None:
        if not profiles:
            raise ScenarioPremiseError(
                "weather compiler requires at least one world-data profile"
            )
        self._profiles: dict[str, StormExternalDriverProfile] = {}
        for profile in profiles:
            if profile.profile_ref in self._profiles:
                raise ScenarioPremiseError(
                    f"duplicate storm profile_ref: {profile.profile_ref}"
                )
            self._profiles[profile.profile_ref] = profile

    def compile(
        self,
        premise: ScenarioPremise,
        elements: tuple[PremiseElement, ...],
        *,
        seed: int,
    ) -> tuple[Mapping[str, Any], ...]:
        if any(not isinstance(item, ProfiledExternalSituation) for item in elements):
            raise ScenarioPremiseError(
                "weather compiler only accepts profiled external situations"
            )
        declarations = [
            self._compile_element(premise, element, seed=seed) for element in elements
        ]
        return tuple(declarations)

    def _compile_element(
        self,
        premise: ScenarioPremise,
        element: ProfiledExternalSituation,
        *,
        seed: int,
    ) -> Mapping[str, Any]:
        profile = self._profiles.get(element.profile_ref)
        if profile is None:
            raise ScenarioPremiseError(
                f"{element.element_ref}: unknown weather world-data profile "
                f"{element.profile_ref}"
            )
        areas = tuple(
            place_ref
            for place_ref in element.place_refs
            if place_ref.startswith("area:")
        )
        if len(areas) != 1:
            raise ScenarioPremiseError(
                f"{element.element_ref}: storm forecast requires exactly one area ref"
            )
        window = premise.require_window(element.time_window_ref)
        maximum_path = sum(stage.delay_sec_range[1] for stage in profile.stages)
        if maximum_path > window.duration_sec:
            raise ScenarioPremiseError(
                f"{element.element_ref}: weather profile exceeds premise time window"
            )
        identity = {
            "element_ref": element.element_ref,
            "premise_ref": premise.premise_ref,
            "profile_ref": profile.profile_ref,
        }
        raw = json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        suffix = hashlib.sha256(raw).hexdigest()[:20]
        graph_ref = f"causal-graph:external-driver-{suffix}"
        correlation_ref = f"causal-correlation:external-driver-{suffix}"
        hazard_ref = f"hazard:external-driver-{suffix}"
        root_ref = f"causal-node:external-driver-{suffix}-{profile.stages[0].phase}"
        nodes: list[dict[str, Any]] = []
        previous_ref = root_ref
        elapsed_sec = 0
        for index, stage in enumerate(profile.stages):
            node_ref = f"causal-node:external-driver-{suffix}-{stage.phase}"
            delay_sec = _sample_int(
                seed,
                identity={**identity, "phase": stage.phase, "field": "delay"},
                minimum=stage.delay_sec_range[0],
                maximum=stage.delay_sec_range[1],
            )
            elapsed_sec += delay_sec
            wind_speed = _sample_float(
                seed,
                identity={**identity, "phase": stage.phase, "field": "wind"},
                minimum=stage.wind_speed_mps_range[0],
                maximum=stage.wind_speed_mps_range[1],
            )
            rainfall = _sample_float(
                seed,
                identity={**identity, "phase": stage.phase, "field": "rainfall"},
                minimum=stage.rainfall_mm_per_hour_range[0],
                maximum=stage.rainfall_mm_per_hour_range[1],
            )
            parent_ref = node_ref if index == 0 else previous_ref
            observed_at = window.starts_at + timedelta(seconds=elapsed_sec)
            nodes.append(
                {
                    "causal_graph_ref": graph_ref,
                    "causal_node_ref": node_ref,
                    "root_causal_node_refs": [root_ref],
                    "parent_causal_node_refs": [parent_ref],
                    "causal_correlation_refs": [correlation_ref],
                    "source_ref": profile.source_ref,
                    "event_type": WorldEvents.HAZARD_OBSERVATION_RECORDED,
                    "payload": {
                        "area": areas[0],
                        "hazard_ref": hazard_ref,
                        "observation_ref": (
                            f"observation:external-driver-{suffix}-{stage.phase}"
                        ),
                        "hazard_kind": profile.hazard_kind,
                        "observed_at": observed_at.isoformat(),
                        "wind_speed_mps": wind_speed,
                        "rainfall_mm_per_hour": rainfall,
                    },
                    "delay": {
                        "minimum_sec": delay_sec,
                        "maximum_sec": delay_sec,
                    },
                }
            )
            previous_ref = node_ref
        return {
            "schema_id": CAUSAL_GRAPH_SCHEMA_ID,
            "graph_ref": graph_ref,
            "starts_at": window.starts_at.isoformat(),
            "horizon_sec": window.duration_sec,
            "sources": [
                {
                    "source_ref": profile.source_ref,
                    "kind": "world_data",
                    "producer_system": "external-driver",
                }
            ],
            "nodes": nodes,
        }


def build_external_driver_compiler_registry(
    world_profiles: Mapping[str, Any],
) -> ExternalDriverCompilerRegistry:
    """Build registered domain compilers from engine-owned world-data profiles."""
    if not isinstance(world_profiles, Mapping) or any(
        not isinstance(key, str) for key in world_profiles
    ):
        raise ScenarioPremiseError("world dynamics profiles must be an object")
    rows = world_profiles.get("external_driver_profiles")
    if not isinstance(rows, list) or not rows:
        raise ScenarioPremiseError(
            "world data must declare external_driver_profiles for a scenario premise"
        )
    if any(not isinstance(row, Mapping) for row in rows):
        raise ScenarioPremiseError("external_driver_profiles entries must be objects")
    from .observation_profiles import (
        OBSERVATION_PROFILE_SCHEMA_ID, ObservationProfile, ObservationProfileCompiler,
    )

    weather_profiles = []
    observation_profiles = []
    seen = set()
    for row in rows:
        profile_ref = row.get("profile_ref")
        if not isinstance(profile_ref, str) or profile_ref in seen:
            raise ScenarioPremiseError(f"invalid or duplicate external profile_ref: {profile_ref!r}")
        seen.add(profile_ref)
        schema_id = row.get("schema_id")
        if schema_id == STORM_EXTERNAL_DRIVER_PROFILE_SCHEMA_ID:
            weather_profiles.append(StormExternalDriverProfile.from_mapping(row))
        elif schema_id == OBSERVATION_PROFILE_SCHEMA_ID:
            observation_profiles.append(ObservationProfile.from_mapping(row))
        else:
            raise ScenarioPremiseError(
                f"unknown external-driver profile schema_id: {schema_id!r}"
            )
    registry = ExternalDriverCompilerRegistry()
    if weather_profiles:
        registry.register(StormExternalDriverCompiler(tuple(weather_profiles)))
    if observation_profiles:
        registry.register(ObservationProfileCompiler(tuple(observation_profiles)))
    return registry


def _is_root(node: CausalNode) -> bool:
    node_ref = node.envelope.causal_node_ref
    return node.envelope.root_causal_node_refs == (
        node_ref,
    ) and node.envelope.parent_causal_node_refs == (node_ref,)


@dataclass(frozen=True)
class ScheduledExternalDriverEvent:
    node: CausalNode
    at_sec: int

    def payload(self) -> dict[str, Any]:
        return {**self.node.payload, **self.node.envelope.as_dict()}

    def process_spec(self) -> ProcessSpec:
        suffix = self.node.envelope.causal_node_ref.removeprefix("causal-node:")
        return ProcessSpec.external_observation(
            process_id=f"external-observation:{suffix}",
            start_sec=self.at_sec,
            event_type=self.node.event_type,
            payload=self.payload(),
        )

    def as_dict(self) -> dict[str, Any]:
        spec = self.process_spec()
        return {
            "causal_node_ref": self.node.envelope.causal_node_ref,
            "at_sec": self.at_sec,
            "process": spec.as_dict(),
        }


@dataclass(frozen=True)
class ExternalDriverSchedule:
    graph: CausalGraph
    seed: int
    start_sec: int
    events: tuple[ScheduledExternalDriverEvent, ...]

    def process_specs(self) -> tuple[ProcessSpec, ...]:
        return tuple(event.process_spec() for event in self.events)

    def schedule_bound_violations(self) -> tuple[str, ...]:
        """Validate external timing/dependency bounds, not task reachability."""
        by_ref = {event.node.envelope.causal_node_ref: event for event in self.events}
        violations: list[str] = []
        if len({event.at_sec for event in self.events}) != len(self.events):
            violations.append("scheduled external observations are not staggered")
        horizon_at = self.start_sec + self.graph.horizon_sec
        for event in self.events:
            node = event.node
            node_ref = node.envelope.causal_node_ref
            if event.at_sec > horizon_at:
                violations.append(f"{node_ref}: scheduled after horizon_sec")
            if _is_root(node):
                base_at = self.start_sec
            else:
                parent_ref = node.envelope.parent_causal_node_refs[0]
                base_at = by_ref[parent_ref].at_sec
            delay = event.at_sec - base_at
            if not node.delay.minimum_sec <= delay <= node.delay.maximum_sec:
                violations.append(f"{node_ref}: scheduled delay is outside its range")
            if not _is_root(node) and event.at_sec <= base_at:
                violations.append(f"{node_ref}: child is not after its parent")
        return tuple(violations)

    def as_dict(self) -> dict[str, Any]:
        return {
            "graph": self.graph.as_dict(),
            "seed": self.seed,
            "start_sec": self.start_sec,
            "events": [event.as_dict() for event in self.events],
        }

    def digest(self) -> str:
        raw = json.dumps(
            self.as_dict(),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class ExternalDriverPlanBundle:
    premise: ScenarioPremise
    seed: int
    compiled_at_sec: int
    schedules: tuple[ExternalDriverSchedule, ...]

    def process_specs(self) -> tuple[ProcessSpec, ...]:
        return tuple(
            spec for schedule in self.schedules for spec in schedule.process_specs()
        )

    def digest(self) -> str:
        value = {
            "premise": self.premise.as_dict(),
            "seed": self.seed,
            "compiled_at_sec": self.compiled_at_sec,
            "schedules": [schedule.as_dict() for schedule in self.schedules],
        }
        raw = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return hashlib.sha256(raw).hexdigest()


def _sample_delay(seed: int, graph: CausalGraph, node: CausalNode) -> int:
    delay = node.delay
    return _sample_int(
        seed,
        identity={
            "causal_graph_ref": graph.graph_ref,
            "causal_node_ref": node.envelope.causal_node_ref,
            "parent_causal_node_refs": list(node.envelope.parent_causal_node_refs),
            "maximum_sec": delay.maximum_sec,
            "minimum_sec": delay.minimum_sec,
        },
        minimum=delay.minimum_sec,
        maximum=delay.maximum_sec,
    )


def _world_second(world_epoch: datetime, moment: datetime) -> int:
    if not isinstance(world_epoch, datetime):
        raise CausalContractError("world_epoch must be a timezone-aware datetime")
    try:
        epoch = parse_world_datetime(world_epoch, label="world_epoch")
    except ValueError as exc:
        raise CausalContractError(str(exc)) from exc
    if epoch.microsecond:
        raise CausalContractError("world_epoch must resolve to a whole second")
    elapsed = (moment - epoch).total_seconds()
    whole_second = int(elapsed)
    if elapsed != whole_second:
        raise CausalContractError(
            "causal graph starts_at must align to a whole world second"
        )
    return whole_second


def schedule_external_driver_graph(
    graph: CausalGraph,
    *,
    seed: int,
    world_epoch: datetime,
    current_sec: int,
) -> ExternalDriverSchedule:
    """Schedule one already-compiled engine-owned driver graph."""
    seed = _exact_int(seed, field_name="seed")
    current_sec = _exact_int(current_sec, field_name="current_sec")
    if current_sec < 0:
        raise CausalContractError("current_sec must be non-negative")
    if not isinstance(graph, CausalGraph):
        raise CausalContractError("graph must be a validated CausalGraph")
    start_sec = _world_second(world_epoch, graph.starts_at)
    if start_sec < current_sec:
        raise CausalContractError(
            f"{graph.graph_ref}: starts_at is before current world time"
        )
    by_ref: dict[str, ScheduledExternalDriverEvent] = {}
    used_times: set[int] = set()
    scheduled: list[ScheduledExternalDriverEvent] = []
    for node in graph.nodes:
        if _is_root(node):
            base_at = start_sec
        else:
            parent_ref = node.envelope.parent_causal_node_refs[0]
            base_at = by_ref[parent_ref].at_sec
        minimum_at = base_at + node.delay.minimum_sec
        maximum_at = base_at + node.delay.maximum_sec
        at_sec = base_at + _sample_delay(seed, graph, node)
        width = maximum_at - minimum_at + 1
        for _ in range(width):
            if at_sec not in used_times:
                break
            at_sec = minimum_at + ((at_sec - minimum_at + 1) % width)
        else:
            raise CausalContractError(
                f"{node.envelope.causal_node_ref}: delay range cannot provide "
                "a staggered time"
            )
        event = ScheduledExternalDriverEvent(node, at_sec)
        scheduled.append(event)
        by_ref[node.envelope.causal_node_ref] = event
        used_times.add(at_sec)
    result = ExternalDriverSchedule(graph, seed, start_sec, tuple(scheduled))
    violations = result.schedule_bound_violations()
    if violations:
        raise CausalContractError(
            "external driver schedule violates declared bounds: "
            + "; ".join(violations)
        )
    return result


def compile_external_driver_plans(
    premise_declaration: Mapping[str, Any],
    *,
    seed: int,
    world_epoch: datetime,
    current_sec: int,
    reference_resolver: ScenarioPremiseReferenceResolver,
    compilers: ExternalDriverCompilerRegistry,
    plan_registry: ExternalDriverPlanRegistry,
    event_contracts: EventContractRegistry,
) -> ExternalDriverPlanBundle:
    """Compile Task premise through registered engine domain compilers."""
    seed = _exact_int(seed, field_name="seed")
    current_sec = _exact_int(current_sec, field_name="current_sec")
    if current_sec < 0:
        raise CausalContractError("current_sec must be non-negative")
    if not isinstance(compilers, ExternalDriverCompilerRegistry):
        raise CausalContractError("compilers must be an ExternalDriverCompilerRegistry")
    if not isinstance(plan_registry, ExternalDriverPlanRegistry):
        raise CausalContractError("plan_registry must be an ExternalDriverPlanRegistry")
    if not isinstance(event_contracts, EventContractRegistry):
        raise CausalContractError("event_contracts must be an EventContractRegistry")
    premise = ScenarioPremise.from_mapping(premise_declaration)
    premise.validate_domain_references(reference_resolver)
    declarations = compilers.compile_declarations(premise, seed=seed)
    graphs = tuple(
        CausalGraph.from_mapping(
            declaration,
            event_contracts=event_contracts,
        )
        for declaration in declarations
    )
    schedules = tuple(
        schedule_external_driver_graph(
            graph,
            seed=seed,
            world_epoch=world_epoch,
            current_sec=current_sec,
        )
        for graph in graphs
    )
    for schedule in schedules:
        for spec in schedule.process_specs():
            event_contracts.normalize(
                Event(
                    spec.config["event_type"],
                    spec.config["payload"],
                    "system:external-driver",
                    CATEGORY_WORLD,
                ),
                require_causal_role=CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
            )
    plan_registry.register_many(graphs)
    return ExternalDriverPlanBundle(premise, seed, current_sec, schedules)
