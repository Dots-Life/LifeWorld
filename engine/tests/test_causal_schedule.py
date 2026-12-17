from __future__ import annotations

import dataclasses
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import lifeworld.core.event_contracts as event_contracts_module
from lifeworld.core.causality import (
    CAUSAL_ENVELOPE_FIELDS,
    CausalContractError,
    CausalDerivation,
    CausalEnvelope,
    CausalGraph,
    DerivedCausalSource,
    DerivedCausalSourceRegistry,
    ExternalDriverPlanRegistry,
    RealizedCausalLedger,
)
from lifeworld.core.clock import WorldClock
from lifeworld.core.event_bus import EventBus
from lifeworld.core.event_contracts import (
    CAUSAL_ROLE_DERIVED_ONLY,
    CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
    CAUSAL_ROLE_INTERNAL,
    EventContractError,
    build_builtin_event_registry,
)
from lifeworld.core.events import (
    CATEGORY_SYSTEM,
    CATEGORY_WORLD,
    Event,
    SystemEvents,
    WorldEvents,
)
from lifeworld.core.producers import producer_system_for_source
from lifeworld.simulation.causal_schedule import (
    StormExternalDriverCompiler,
    StormExternalDriverProfile,
    build_external_driver_compiler_registry,
    compile_external_driver_plans,
    schedule_external_driver_graph,
)
from lifeworld.simulation.host import BackgroundProcessHost
from lifeworld.simulation.processes import (
    ProcessContext,
    ProcessDefinitionError,
    ProcessSpec,
    evaluator_for,
)
from lifeworld.simulation.scenario_premise import (
    ExternalDriverCompilerRegistry,
    PlannedActivity,
    ProfiledExternalSituation,
    ScenarioPremise,
    ScenarioPremiseError,
)


FIXTURE_DIR = Path(__file__).parent / "causal_fixtures"
ENGINE_GRAPH_FIXTURE = FIXTURE_DIR / "typhoon_causal_graph.json"
PREMISE_FIXTURES = {
    "concert": FIXTURE_DIR / "scenario_premise_concert.json",
    "debt": FIXTURE_DIR / "scenario_premise_debt_collection.json",
    "storm": FIXTURE_DIR / "scenario_premise_storm_travel.json",
}
STORM_PROFILE_FIXTURE = FIXTURE_DIR / "storm_external_driver_profile.json"
DERIVED_EVENT_TYPES = tuple(
    sorted(
        {
            SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
            SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
        }
    )
)


GRAPH_EPOCH = datetime.fromisoformat("2026-09-01T00:00:00+08:00")
PREMISE_EPOCH = datetime.fromisoformat("2026-09-01T08:00:00+08:00")
EARLY_PREMISE_EPOCH = datetime.fromisoformat("2026-09-01T07:00:00+08:00")


class _FixtureReferenceResolver:
    def require_capability_ref(self, value: str) -> None:
        assert value.startswith("capability:")

    def require_business_record_ref(self, value: str) -> None:
        assert value.startswith("business-record:")

    def require_organization_ref(self, value: str) -> None:
        assert value.startswith("organization:")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _fixture() -> dict:
    return _read(ENGINE_GRAPH_FIXTURE)


def _premise(name: str) -> dict:
    return _read(PREMISE_FIXTURES[name])


def _contracts():
    return build_builtin_event_registry()


def _compiled(
    *,
    seed: int = 907,
) -> tuple[ExternalDriverPlanRegistry, object]:
    contracts = _contracts()
    graph = CausalGraph.from_mapping(
        _fixture(),
        event_contracts=contracts,
    )
    registry = ExternalDriverPlanRegistry()
    registry.register(graph)
    schedule = schedule_external_driver_graph(
        graph,
        seed=seed,
        world_epoch=GRAPH_EPOCH,
        current_sec=0,
    )
    return registry, schedule


def _compiled_premise(
    *,
    seed: int = 907,
    world_epoch: datetime = PREMISE_EPOCH,
    current_sec: int = 0,
):
    compilers = ExternalDriverCompilerRegistry()
    profile = StormExternalDriverProfile.from_mapping(_read(STORM_PROFILE_FIXTURE))
    compilers.register(StormExternalDriverCompiler((profile,)))
    return compile_external_driver_plans(
        _premise("storm"),
        seed=seed,
        world_epoch=world_epoch,
        current_sec=current_sec,
        reference_resolver=_FixtureReferenceResolver(),
        compilers=compilers,
        plan_registry=ExternalDriverPlanRegistry(),
        event_contracts=_contracts(),
    )


def _derived_sources() -> DerivedCausalSourceRegistry:
    registry = DerivedCausalSourceRegistry()
    registry.register(
        DerivedCausalSource.create(
            source_ref="source:regional-impact-model",
            producer_system="regional-impact",
            producer_process_ref="process:regional-impact",
            event_types=DERIVED_EVENT_TYPES,
        )
    )
    return registry


def _commit_authored(
    registry: ExternalDriverPlanRegistry,
    schedule,
) -> tuple[EventBus, RealizedCausalLedger, tuple[Event, ...]]:
    bus = EventBus(WorldClock(), _contracts())
    ledger = RealizedCausalLedger(registry, _derived_sources())
    committed: list[Event] = []
    for scheduled in schedule.events:
        event = bus.publish(
            Event(
                scheduled.node.event_type,
                scheduled.payload(),
                "system:external-driver",
                CATEGORY_WORLD,
            )
        )
        ledger.append_committed(event)
        committed.append(event)
    return bus, ledger, tuple(committed)


def _derivation(
    event_type: str,
    *,
    tick: int = 0,
    discriminator: str = "regional-output",
    input_refs: tuple[str, ...] = ("observation:typhoon-lanhai:initial",),
) -> CausalDerivation:
    return CausalDerivation.from_mapping(
        {
            "producer_process_ref": "process:regional-impact",
            "tick": tick,
            "input_refs": list(input_refs),
            "event_type": event_type,
            "output_discriminator": discriminator,
        }
    )


def _derived_payload(
    envelope: CausalEnvelope,
    derivation: CausalDerivation,
    *,
    value_field: str = "capacity_ratio",
    value: float = 0.61,
) -> dict:
    return {
        "area": "area:xihe",
        value_field: value,
        "unit": "ratio",
        "profile_ref": "regional-impact-profile:synthetic-xihe",
        "driver_observation_refs": list(derivation.input_refs),
        "inputs": {
            "rainfall_mm_per_hour": 38.0,
            "wind_speed_mps": 31.0,
        },
        "causal_derivation": derivation.as_dict(),
        **envelope.as_dict(),
    }


def _stamp(event: Event, *, event_id: str) -> Event:
    return event.with_meta(
        event_id=event_id,
        seq=100,
        at_sec=100,
        datetime="2026-09-01T00:01:40+08:00",
        causal_chain_id="chain_test",
        parent_event_id=None,
    )


def test_engine_driver_graph_parser_is_closed_and_horizon_is_required() -> None:
    unknown = _fixture()
    unknown["unknown"] = True
    with pytest.raises(CausalContractError, match="unknown fields"):
        CausalGraph.from_mapping(unknown, event_contracts=_contracts())

    missing_horizon = _fixture()
    del missing_horizon["horizon_sec"]
    with pytest.raises(CausalContractError, match="missing required fields"):
        CausalGraph.from_mapping(
            missing_horizon,
            event_contracts=_contracts(),
        )

    missing_start = _fixture()
    del missing_start["starts_at"]
    with pytest.raises(CausalContractError, match="missing required fields"):
        CausalGraph.from_mapping(
            missing_start,
            event_contracts=_contracts(),
        )

    short_horizon = _fixture()
    short_horizon["horizon_sec"] = 5000
    with pytest.raises(CausalContractError, match="exceeds horizon_sec"):
        CausalGraph.from_mapping(short_horizon, event_contracts=_contracts())


def test_same_seed_replays_identical_engine_driver_forest_schedule() -> None:
    _, first = _compiled(seed=907)
    _, replay = _compiled(seed=907)

    assert first.digest() == replay.digest()
    assert first.process_specs() == replay.process_specs()
    assert first.schedule_bound_violations() == ()
    assert len({event.at_sec for event in first.events}) == len(first.events)
    assert max(event.at_sec for event in first.events) <= first.graph.horizon_sec
    assert all(spec.start_sec != 7200 for spec in first.process_specs())
    contracts = _contracts()
    assert all(
        contracts.is_external_driver_only(event.node.event_type)
        for event in first.events
    )
    assert len(first.graph.root_nodes) == 2
    assert len(first.graph.causal_correlation_refs) == 2

    accident = next(
        event.node
        for event in first.events
        if event.node.event_type == WorldEvents.TRAFFIC_ACCIDENT_REPORTED
    )
    assert accident.envelope.parent_causal_node_refs == (
        accident.envelope.causal_node_ref,
    )
    assert "typhoon" not in accident.envelope.causal_correlation_refs[0]


def test_alternate_seed_changes_engine_jitter_but_preserves_graph_bounds() -> None:
    _, baseline = _compiled(seed=907)
    _, alternate = _compiled(seed=908)

    assert baseline.digest() != alternate.digest()
    assert [event.at_sec for event in baseline.events] != [
        event.at_sec for event in alternate.events
    ]
    assert alternate.schedule_bound_violations() == ()
    assert [event.node.envelope for event in baseline.events] == [
        event.node.envelope for event in alternate.events
    ]
    assert [event.node.payload for event in baseline.events] == [
        event.node.payload for event in alternate.events
    ]


def test_same_premise_and_seed_replay_exact_driver_plan_digest() -> None:
    first = _compiled_premise(seed=907)
    replay = _compiled_premise(seed=907)

    assert first.digest() == replay.digest()
    assert first.process_specs() == replay.process_specs()
    assert all(
        schedule.schedule_bound_violations() == () for schedule in first.schedules
    )


def test_premise_window_is_anchored_to_world_epoch_and_expiry_fails_closed() -> None:
    future = _compiled_premise(
        world_epoch=EARLY_PREMISE_EPOCH,
        current_sec=0,
    )
    schedule = future.schedules[0]
    assert schedule.start_sec == 3600
    assert min(event.at_sec for event in schedule.events) >= 3600
    assert all(
        datetime.fromisoformat(event.node.payload["observed_at"]) >= PREMISE_EPOCH
        for event in schedule.events
    )

    with pytest.raises(CausalContractError, match="before current world time"):
        _compiled_premise(
            world_epoch=EARLY_PREMISE_EPOCH,
            current_sec=3601,
        )


def test_alternate_seed_changes_physical_trajectory_within_world_data_bounds() -> None:
    baseline = _compiled_premise(seed=907)
    alternate = _compiled_premise(seed=908)
    profile = StormExternalDriverProfile.from_mapping(_read(STORM_PROFILE_FIXTURE))

    assert baseline.digest() != alternate.digest()
    baseline_payloads = [
        event.node.payload
        for schedule in baseline.schedules
        for event in schedule.events
    ]
    alternate_payloads = [
        event.node.payload
        for schedule in alternate.schedules
        for event in schedule.events
    ]
    assert baseline_payloads != alternate_payloads
    for bundle in (baseline, alternate):
        events = bundle.schedules[0].events
        assert events[-1].at_sec <= bundle.schedules[0].graph.horizon_sec
        for event, stage in zip(events, profile.stages, strict=True):
            payload = event.node.payload
            assert (
                stage.wind_speed_mps_range[0]
                <= payload["wind_speed_mps"]
                <= stage.wind_speed_mps_range[1]
            )
            assert (
                stage.rainfall_mm_per_hour_range[0]
                <= payload["rainfall_mm_per_hour"]
                <= stage.rainfall_mm_per_hour_range[1]
            )


def test_external_observation_evaluator_preserves_causal_envelope() -> None:
    _, schedule = _compiled()
    spec = schedule.process_specs()[1]
    decision = evaluator_for("external_observation")(
        ProcessContext(
            spec=spec,
            now_sec=spec.start_sec,
            tick=0,
            hour=0,
            weekday=0,
            seed=907,
            state={},
            macro={},
            view={},
        )
    )

    command = decision.commands[0]
    authored_payload = spec.config["payload"]
    assert command.correlation_id == ""
    assert command.source == "system:external-driver"
    assert {
        field_name: command.payload["payload"][field_name]
        for field_name in CAUSAL_ENVELOPE_FIELDS
    } == {
        field_name: authored_payload[field_name]
        for field_name in CAUSAL_ENVELOPE_FIELDS
    }


@pytest.mark.parametrize("kind", ["root_event", "external_observation"])
def test_task_world_dynamics_cannot_declare_event_processes(kind: str) -> None:
    row = {
        "process_id": "task-authored-event",
        "kind": kind,
        "start_sec": 0,
        "interval_sec": 1,
        "event_type": WorldEvents.HAZARD_OBSERVATION_RECORDED,
        "payload": {},
    }
    with pytest.raises(ProcessDefinitionError, match="removed|engine-generated"):
        ProcessSpec.from_dict(row)

    host = BackgroundProcessHost(
        SimpleNamespace(bus=SimpleNamespace(contracts=_contracts()))
    )
    with pytest.raises(ProcessDefinitionError, match="removed|engine-generated"):
        host.configure(
            {
                "schema_id": "lifeworld.world-dynamics",
                "background_processes": [row],
            }
        )


@pytest.mark.parametrize(
    ("name", "compiler_ref", "driver_type"),
    [
        ("storm", "domain-compiler:weather", "storm_forecast"),
        ("concert", "domain-compiler:event", "profiled_external_situation"),
    ],
)
def test_generic_premise_fixtures_route_only_through_registered_domain_compilers(
    name: str,
    compiler_ref: str,
    driver_type: str,
) -> None:
    premise = ScenarioPremise.from_mapping(_premise(name))

    class ProbeCompiler:
        element_types = (driver_type,)

        def __init__(self) -> None:
            self.compiler_ref = compiler_ref

        def compile(self, premise, elements, *, seed):
            raise AssertionError("routing test must not compile domain dynamics")

    registry = ExternalDriverCompilerRegistry()
    registry.register(ProbeCompiler())
    routes = registry.route(premise)

    assert len(routes) == 1
    assert routes[0][0].compiler_ref == compiler_ref
    assert tuple(item.element_type for item in routes[0][1]) == (driver_type,)


@pytest.mark.parametrize("name", ["concert"])
def test_unimplemented_production_domain_compilers_fail_closed(name: str) -> None:
    registry = build_external_driver_compiler_registry(
        {"external_driver_profiles": [_read(STORM_PROFILE_FIXTURE)]}
    )
    premise = ScenarioPremise.from_mapping(_premise(name))

    with pytest.raises(
        ScenarioPremiseError,
        match="no registered domain compiler",
    ):
        registry.route(premise)


@pytest.mark.parametrize(
    "field_name",
    [
        "event_type",
        "payload",
        "delay",
        "labor_availability_ratio",
        "organization_capacity",
        "inventory_count",
        "rainfall_mm_per_hour",
        "recovery_status",
        "wind_speed_mps",
    ],
)
def test_task_scenario_premise_rejects_low_level_or_derived_fields(
    field_name: str,
) -> None:
    value = _premise("storm")
    value["elements"][0][field_name] = "forbidden"
    with pytest.raises(ScenarioPremiseError, match="authoring is forbidden"):
        ScenarioPremise.from_mapping(value)


def test_premise_elements_are_a_strict_per_kind_union() -> None:
    storm = ScenarioPremise.from_mapping(_premise("storm"))
    assert isinstance(storm.elements[0], ProfiledExternalSituation)
    assert isinstance(storm.elements[1], PlannedActivity)
    assert "participant_refs" not in storm.elements[0].as_dict()
    assert storm.elements[1].capability_ref.startswith("capability:")

    concert = ScenarioPremise.from_mapping(_premise("concert"))
    assert concert.participants == ()
    assert isinstance(concert.elements[0], ProfiledExternalSituation)
    assert "participant_refs" not in concert.elements[0].as_dict()
    assert "related_refs" not in json.dumps(
        [premise.as_dict() for premise in (storm, concert)]
    )


def test_premise_domain_references_delegate_to_owner_resolver() -> None:
    calls: list[tuple[str, str]] = []

    class Resolver:
        def require_capability_ref(self, value: str) -> None:
            calls.append(("capability", value))

        def require_business_record_ref(self, value: str) -> None:
            calls.append(("business_record", value))

        def require_organization_ref(self, value: str) -> None:
            calls.append(("organization", value))

    ScenarioPremise.from_mapping(_premise("storm")).validate_domain_references(
        Resolver()
    )
    assert calls == [("capability", "capability:c09-fixture.planned-activity")]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value["elements"][1].pop("capability_ref"),
        lambda value: value["elements"][1].update(
            {"profile_ref": "scenario-profile:not-a-plan-field"}
        ),
        lambda value: value["elements"][0].update(
            {"participant_refs": ["persona:lin-yao"]}
        ),
        lambda value: value["elements"][0].update(
            {"related_refs": ["forecast:untyped-bucket"]}
        ),
    ],
)
def test_premise_element_kinds_reject_missing_or_cross_kind_fields(mutation) -> None:
    value = _premise("storm")
    mutation(value)
    with pytest.raises(ScenarioPremiseError, match="missing required|unknown fields"):
        ScenarioPremise.from_mapping(value)


def test_removed_debt_premise_is_rejected_business_records_belong_to_packages():
    with pytest.raises(ScenarioPremiseError):
        ScenarioPremise.from_mapping(_premise("debt"))


def test_event_contract_causal_role_is_the_only_authoring_classification() -> None:
    contracts = _contracts()
    assert (
        contracts.causal_role(WorldEvents.HAZARD_OBSERVATION_RECORDED)
        == CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY
    )
    assert (
        contracts.causal_role(WorldEvents.WEATHER_CHANGED) == CAUSAL_ROLE_DERIVED_ONLY
    )
    assert (
        contracts.causal_role(SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED)
        == CAUSAL_ROLE_DERIVED_ONLY
    )
    assert contracts.causal_role("AsyncActionBlocked") == CAUSAL_ROLE_INTERNAL


@pytest.mark.parametrize(
    "event_type",
    [
        WorldEvents.WEATHER_CHANGED,
        WorldEvents.POLICY_CHANGED,
        WorldEvents.TRAFFIC_ACCIDENT,
        WorldEvents.HEALTH_PRESSURE_CHANGED,
        WorldEvents.LABOR_AVAILABILITY_CHANGED,
        WorldEvents.INFRASTRUCTURE_RESTORED,
        WorldEvents.SUPPLY_RECOVERED,
    ],
)
def test_state_changing_events_are_not_causal_authoring_inputs(
    event_type: str,
) -> None:
    declaration = _fixture()
    declaration["nodes"][0]["event_type"] = event_type

    with pytest.raises(
        CausalContractError,
        match="not classified external-driver-only",
    ):
        CausalGraph.from_mapping(
            declaration,
            event_contracts=_contracts(),
        )


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda value: value.update({"unknown": True}), "unknown fields"),
        (
            lambda value: value.update({"graph_ref": "source:not-a-graph"}),
            "graph_ref must use the causal-graph namespace",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"causal_node_ref": "source:not-a-node"}
            ),
            "causal_node_ref must use the causal-node namespace",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"causal_correlation_refs": ["causal-node:not-a-correlation"]}
            ),
            "causal_correlation_ref must use the causal-correlation namespace",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"source_ref": "causal-node:not-a-source"}
            ),
            "source_ref must use the source namespace",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"causal_graph_ref": "causal-graph:missing"}
            ),
            "causal_graph_ref does not resolve",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"root_causal_node_refs": ["causal-node:missing:root"]}
            ),
            "root causal node does not match",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"parent_causal_node_refs": ["causal-node:missing:parent"]}
            ),
            "declared earlier",
        ),
        (
            lambda value: value["nodes"][1]["payload"].update(
                {"when_agent": {"tool_call": "sleep"}}
            ),
            "Agent-conditioned",
        ),
        (
            lambda value: value["nodes"][1]["payload"].update({1: "invalid"}),
            "field names must be strings",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"event_type": (value["nodes"][1]["event_type"] + " ")}
            ),
            "exact non-empty string",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"source_ref": "source:unregistered"}
            ),
            "unknown source_ref",
        ),
        (
            lambda value: value["nodes"][1].update(
                {"causal_node_ref": (value["nodes"][0]["causal_node_ref"])}
            ),
            "duplicate causal_node_ref",
        ),
        (
            lambda value: value["nodes"][1].update(
                {
                    "parent_causal_node_refs": [
                        "causal-node:z",
                        "causal-node:a",
                    ]
                }
            ),
            "canonical order",
        ),
        (
            lambda value: value["nodes"][1].update(
                {
                    "root_causal_node_refs": [
                        value["nodes"][0]["causal_node_ref"],
                        value["nodes"][0]["causal_node_ref"],
                    ]
                }
            ),
            "unique references",
        ),
    ],
)
def test_malformed_or_agent_conditioned_graphs_fail_closed(
    mutation,
    message: str,
) -> None:
    declaration = _fixture()
    mutation(declaration)

    with pytest.raises(CausalContractError, match=message):
        CausalGraph.from_mapping(
            declaration,
            event_contracts=_contracts(),
        )


def test_cross_component_authored_parent_or_correlation_is_rejected() -> None:
    declaration = _fixture()
    accident = declaration["nodes"][2]
    policy = declaration["nodes"][3]
    policy["parent_causal_node_refs"] = [accident["causal_node_ref"]]
    with pytest.raises(CausalContractError, match="root causal node"):
        CausalGraph.from_mapping(
            declaration,
            event_contracts=_contracts(),
        )

    declaration = _fixture()
    declaration["nodes"][2]["causal_correlation_refs"] = [
        "causal-correlation:typhoon-observation"
    ]
    with pytest.raises(CausalContractError, match="already owned"):
        CausalGraph.from_mapping(
            declaration,
            event_contracts=_contracts(),
        )


def test_external_driver_profiles_cannot_self_grant_model_authority() -> None:
    declaration = _fixture()
    declaration["sources"][0]["kind"] = "model"
    with pytest.raises(
        CausalContractError,
        match="sources must be observations or publications",
    ):
        CausalGraph.from_mapping(
            declaration,
            event_contracts=_contracts(),
        )

    declaration = _fixture()
    declaration["sources"][0]["producer_system"] = "other"
    with pytest.raises(
        CausalContractError,
        match="must be owned by external-driver",
    ):
        CausalGraph.from_mapping(
            declaration,
            event_contracts=_contracts(),
        )


def test_registry_rejects_duplicate_correlation_across_graphs() -> None:
    first = CausalGraph.from_mapping(_fixture(), event_contracts=_contracts())
    second_declaration = json.loads(
        json.dumps(_fixture())
        .replace(
            "causal-graph:typhoon-observations",
            "causal-graph:other-observations",
        )
        .replace(
            "causal-node:typhoon-observations",
            "causal-node:other-observations",
        )
    )
    second = CausalGraph.from_mapping(second_declaration, event_contracts=_contracts())
    registry = ExternalDriverPlanRegistry()
    registry.register(first)

    with pytest.raises(
        CausalContractError,
        match="duplicate causal_correlation_refs",
    ):
        registry.register(second)


def test_external_observation_contract_requires_complete_array_envelope() -> None:
    contracts = build_builtin_event_registry()
    payload = dict(_fixture()["nodes"][0]["payload"])
    with pytest.raises(EventContractError, match="missing required fields"):
        contracts.normalize(
            Event(
                WorldEvents.HAZARD_OBSERVATION_RECORDED,
                payload,
                "system:external-driver",
                CATEGORY_WORLD,
            )
        )

    _, schedule = _compiled()
    complete = schedule.events[0].payload()
    partial = deepcopy(complete)
    del partial["parent_causal_node_refs"]
    with pytest.raises(EventContractError, match="missing required fields"):
        contracts.normalize(
            Event(
                WorldEvents.HAZARD_OBSERVATION_RECORDED,
                partial,
                "system:external-driver",
                CATEGORY_WORLD,
            )
        )

    with pytest.raises(
        EventContractError,
        match="does not match payload envelope",
    ):
        contracts.normalize(
            Event(
                WorldEvents.HAZARD_OBSERVATION_RECORDED,
                complete,
                "system:external-driver",
                CATEGORY_WORLD,
                root_causal_node_refs=("causal-node:different:root",),
            )
        )


def test_event_occurrence_identity_is_separate_from_causal_provenance() -> None:
    registry, schedule = _compiled()
    bus, ledger, committed = _commit_authored(registry, schedule)
    first = committed[0]

    assert first.event_id == "evt_0"
    assert first.correlation_id == ""
    assert first.causal_provenance() == schedule.events[0].node.envelope.as_dict()
    assert first.to_dict()["event_id"] == "evt_0"
    assert first.to_dict()["causal_node_ref"].startswith("causal-node:")
    assert ledger.records()[0].origin_kind == "authored_exogenous"
    assert bus.log == list(committed)


def test_realized_multi_parent_derivation_is_stable_and_rebuildable() -> None:
    registry, schedule = _compiled()
    bus, ledger, committed = _commit_authored(registry, schedule)
    parent_refs = tuple(
        sorted(
            {
                schedule.events[0].node.envelope.causal_node_ref,
                schedule.events[2].node.envelope.causal_node_ref,
            }
        )
    )
    input_refs = tuple(
        sorted(
            {
                "observation:typhoon-lanhai:initial",
                "report:xihe:ring-road:20260901",
            }
        )
    )
    derivation = _derivation(
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        input_refs=input_refs,
    )
    envelope = ledger.derive_child(
        parent_refs,
        source_ref="source:regional-impact-model",
        derivation=derivation,
    )
    replay_envelope = ledger.derive_child(
        parent_refs,
        source_ref="source:regional-impact-model",
        derivation=derivation,
    )
    assert envelope == replay_envelope
    assert envelope.parent_causal_node_refs == parent_refs
    assert len(envelope.root_causal_node_refs) == 2
    assert len(envelope.causal_correlation_refs) == 2

    derived = bus.publish(
        Event(
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
            _derived_payload(envelope, derivation),
            "system:regional-impact",
            CATEGORY_SYSTEM,
        )
    )
    record = ledger.append_committed(derived)
    rebuilt = RealizedCausalLedger.rebuild(
        registry,
        _derived_sources(),
        bus.log,
    )

    assert record.origin_kind == "realized_process"
    assert record.derivation == derivation
    assert rebuilt.digest() == ledger.digest()
    assert [item.origin_kind for item in rebuilt.records()] == [
        *(["authored_exogenous"] * len(committed)),
        "realized_process",
    ]


def test_derived_identity_changes_with_each_declared_identity_input() -> None:
    registry, schedule = _compiled()
    _, ledger, _ = _commit_authored(registry, schedule)
    parents = (schedule.events[0].node.envelope.causal_node_ref,)
    baseline_derivation = _derivation(SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED)
    baseline = ledger.derive_child(
        parents,
        source_ref="source:regional-impact-model",
        derivation=baseline_derivation,
    )
    variants = (
        _derivation(
            SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
        ),
        _derivation(
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
            tick=1,
        ),
        _derivation(
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
            discriminator="another-output",
        ),
        _derivation(
            SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
            input_refs=("observation:typhoon-lanhai:followup",),
        ),
    )

    assert (
        len(
            {
                baseline.causal_node_ref,
                *(
                    ledger.derive_child(
                        parents,
                        source_ref="source:regional-impact-model",
                        derivation=item,
                    ).causal_node_ref
                    for item in variants
                ),
            }
        )
        == 5
    )


def test_forged_derived_hash_and_parent_union_fail_closed() -> None:
    registry, schedule = _compiled()
    _, ledger, _ = _commit_authored(registry, schedule)
    parents = tuple(
        sorted(
            {
                schedule.events[0].node.envelope.causal_node_ref,
                schedule.events[2].node.envelope.causal_node_ref,
            }
        )
    )
    derivation = _derivation(
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        input_refs=(
            "observation:typhoon-lanhai:initial",
            "report:xihe:ring-road:20260901",
        ),
    )
    envelope = ledger.derive_child(
        parents,
        source_ref="source:regional-impact-model",
        derivation=derivation,
    )
    contracts = build_builtin_event_registry()

    forged_node = dataclasses.replace(
        envelope,
        causal_node_ref=("causal-node:typhoon-observations:realized:forged"),
    )
    forged = _stamp(
        contracts.normalize(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                _derived_payload(forged_node, derivation),
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        ),
        event_id="evt_forged",
    )
    with pytest.raises(
        CausalContractError,
        match="does not match deterministic derivation",
    ):
        ledger.append_committed(forged)

    missing_root = dataclasses.replace(
        envelope,
        root_causal_node_refs=(schedule.events[0].node.envelope.causal_node_ref,),
    )
    forged_union = _stamp(
        contracts.normalize(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                _derived_payload(missing_root, derivation),
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        ),
        event_id="evt_forged_union",
    )
    with pytest.raises(
        CausalContractError,
        match="does not match deterministic derivation",
    ):
        ledger.append_committed(forged_union)


def test_derived_missing_parent_source_derivation_or_owner_fails_closed() -> None:
    registry, schedule = _compiled()
    derived_sources = _derived_sources()
    empty = RealizedCausalLedger(registry, derived_sources)
    derivation = _derivation(SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED)
    parent_ref = schedule.events[0].node.envelope.causal_node_ref

    with pytest.raises(CausalContractError, match="has not been realized"):
        empty.derive_child(
            (parent_ref,),
            source_ref="source:regional-impact-model",
            derivation=derivation,
        )

    _, ledger, _ = _commit_authored(registry, schedule)
    envelope = ledger.derive_child(
        (parent_ref,),
        source_ref="source:regional-impact-model",
        derivation=derivation,
    )
    contracts = build_builtin_event_registry()
    payload = _derived_payload(envelope, derivation)
    del payload["causal_derivation"]
    with pytest.raises(EventContractError, match="missing required fields"):
        contracts.normalize(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                payload,
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        )

    unknown_source = dataclasses.replace(
        envelope,
        source_ref="source:unknown-derived",
    )
    unknown = _stamp(
        contracts.normalize(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                _derived_payload(unknown_source, derivation),
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        ),
        event_id="evt_unknown_source",
    )
    with pytest.raises(
        CausalContractError,
        match="unknown derived source_ref",
    ):
        ledger.append_committed(unknown)

    wrong_owner = _stamp(
        contracts.normalize(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                _derived_payload(envelope, derivation),
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        ),
        event_id="evt_wrong_owner",
    )
    wrong_owner = dataclasses.replace(
        wrong_owner,
        source="system:other",
    )
    with pytest.raises(
        CausalContractError,
        match="does not own derived source",
    ):
        ledger.append_committed(wrong_owner)


@pytest.mark.parametrize(
    "source",
    [
        None,
        True,
        "",
        " simulation",
        "simulation ",
        "local weather service",
        "mystery:value",
        "system:too:many",
    ],
)
def test_neutral_producer_resolver_rejects_malformed_sources(source) -> None:
    with pytest.raises((TypeError, ValueError)):
        producer_system_for_source(source)


def test_neutral_producer_resolver_is_the_only_consumer_truth() -> None:
    assert (
        event_contracts_module.producer_system_for_source is producer_system_for_source
    )
    assert producer_system_for_source("system:simulation") == "simulation"
    assert producer_system_for_source("task:world") == "task_world"
    assert producer_system_for_source("offline:archive") == "offline_data"
    assert producer_system_for_source("actor:user") == "actor"
    assert producer_system_for_source("app:test") == "app:test"
    assert producer_system_for_source("test") == "test"


def test_legacy_policy_source_ref_is_not_a_causal_envelope() -> None:
    contracts = build_builtin_event_registry()
    normalized = contracts.normalize(
        Event(
            WorldEvents.POLICY_CHANGED,
            {
                "kind": "publication",
                "name": "Gazette notice",
                "source_ref": "gazette:2026-09",
            },
            "system:policy",
            CATEGORY_WORLD,
        )
    )

    assert normalized.causal_provenance() is None
    assert all(
        not contract.payload_schema.allow_extra
        for contract in contracts.catalog()
        if contract.projectable
    )
