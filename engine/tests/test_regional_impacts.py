from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from lifeworld.core.causality import (
    CausalGraph,
    ExternalDriverPlanRegistry,
    CausalContractError,
    DerivedCausalSourceRegistry,
    RealizedCausalLedger,
)
from lifeworld.core.clock import WorldClock
from lifeworld.core.event_bus import EventBus
from lifeworld.core.event_contracts import build_builtin_event_registry
from lifeworld.core.events import Event, SystemEvents
from lifeworld.simulation.causal_schedule import schedule_external_driver_graph
from lifeworld.simulation.regional_impacts import (
    RegionalImpactLayers,
    RegionalImpactProfile,
    derive_regional_drivers_for_layers,
    derive_regional_pressure_events,
    dispatch_regional_drivers_if_enabled,
    register_regional_impact_source,
)


FIXTURE_DIR = Path(__file__).parent / "causal_fixtures"
GRAPH_FIXTURE = FIXTURE_DIR / "typhoon_causal_graph.json"
PROFILE_FIXTURE = FIXTURE_DIR / "xihe_regional_impact_profile.json"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _setup():
    contracts = build_builtin_event_registry()
    graph = CausalGraph.from_mapping(
        _load(GRAPH_FIXTURE),
        event_contracts=contracts,
    )
    schedule = schedule_external_driver_graph(
        graph,
        seed=907,
        world_epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"),
        current_sec=0,
    )
    plans = ExternalDriverPlanRegistry()
    plans.register(graph)
    derived_sources = DerivedCausalSourceRegistry()
    register_regional_impact_source(derived_sources)
    ledger = RealizedCausalLedger(plans, derived_sources)
    bus = EventBus(WorldClock(), contracts)
    observation = bus.publish(
        Event(
            schedule.events[0].node.event_type,
            schedule.events[0].payload(),
            "system:external-driver",
            "world",
        )
    )
    ledger.append_committed(observation)
    profile = RegionalImpactProfile.from_mapping(_load(PROFILE_FIXTURE))
    return plans, derived_sources, ledger, bus, observation, profile


def test_profile_is_closed_unitful_area_scoped_and_honest() -> None:
    profile = RegionalImpactProfile.from_mapping(_load(PROFILE_FIXTURE))
    card = profile.model_card()

    assert profile.area == "area:xihe"
    assert profile.weekday_scope == "all_days"
    assert profile.wind_speed_unit == "m/s"
    assert profile.rainfall_rate_unit == "mm/hour"
    assert profile.output_unit == "ratio"
    assert card["calibration_claim"] is False
    assert card["calibration_status"] == "synthetic_assumption"
    assert "actual organization staffing" in card["excluded_interpretations"]


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda row: row.update({"unknown": True}), "unknown fields"),
        (
            lambda row: row.pop("weekday_scope"),
            "missing required fields",
        ),
        (
            lambda row: row.update({"weekday_scope": "weekday"}),
            "must be all_days",
        ),
        (
            lambda row: row.update({"wind_speed_unit": "km/h"}),
            "must be m/s",
        ),
        (
            lambda row: row.update({"wind_reference_mps": 0}),
            "must be >",
        ),
        (
            lambda row: row["components"]["mobility_capacity"].update(
                {"wind_weight": 0.9}
            ),
            "must equal 1",
        ),
        (
            lambda row: row["components"].update({"business_recovery": {}}),
            "unknown fields",
        ),
        (
            lambda row: row.update({"calibration_status": "calibrated"}),
            "synthetic_assumption or uncalibrated",
        ),
    ],
)
def test_profile_malformed_or_false_calibration_claim_fails_closed(
    mutation,
    message: str,
) -> None:
    row = _load(PROFILE_FIXTURE)
    mutation(row)
    with pytest.raises(CausalContractError, match=message):
        RegionalImpactProfile.from_mapping(row)


def test_hazard_observation_derives_only_three_regional_indexes() -> None:
    _, _, ledger, _, observation, profile = _setup()

    first = derive_regional_pressure_events(
        observation,
        ledger=ledger,
        profile=profile,
    )
    replay = derive_regional_pressure_events(
        observation,
        ledger=ledger,
        profile=profile,
    )

    assert [event.to_dict() for event in first] == [event.to_dict() for event in replay]
    assert {event.type for event in first} == {
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
        SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
    }
    for event in first:
        value_field = next(
            field
            for field in (
                "capacity_ratio",
                "throughput_ratio",
                "attendance_pressure_ratio",
            )
            if field in event.payload
        )
        assert 0.0 <= event.payload[value_field] <= 1.0
        assert event.payload["unit"] == "ratio"
        assert event.payload["parent_causal_node_refs"] == [observation.causal_node_ref]
        assert event.payload["root_causal_node_refs"] == [observation.causal_node_ref]
        assert not {
            "availability",
            "business_status",
            "inventory",
            "staffing",
        } & set(event.payload)


def test_regional_outputs_commit_validate_and_rebuild_from_event_journal() -> None:
    authored, sources, ledger, bus, observation, profile = _setup()
    outputs = derive_regional_pressure_events(
        observation,
        ledger=ledger,
        profile=profile,
    )
    committed = []
    for output in outputs:
        event = bus.publish(output)
        ledger.append_committed(event)
        committed.append(event)

    rebuilt = RealizedCausalLedger.rebuild(
        authored,
        sources,
        bus.log,
    )
    assert rebuilt.digest() == ledger.digest()
    assert all(
        record.origin_kind == "realized_process" and record.derivation is not None
        for record in rebuilt.records()[1:]
    )
    assert all(event.event_id for event in committed)


def test_changed_physical_observation_changes_outputs_but_keeps_ranges() -> None:
    authored, _, ledger, bus, observation, profile = _setup()
    baseline = derive_regional_pressure_events(
        observation,
        ledger=ledger,
        profile=profile,
    )

    followup_node = authored.require("causal-graph:typhoon-observations").nodes[1]
    followup = bus.publish(
        Event(
            followup_node.event_type,
            {
                **followup_node.payload,
                **followup_node.envelope.as_dict(),
            },
            "system:external-driver",
            "world",
        )
    )
    ledger.append_committed(followup)
    outputs = derive_regional_pressure_events(
        followup,
        ledger=ledger,
        profile=profile,
    )

    baseline_values = [
        next(
            value
            for key, value in event.payload.items()
            if key.endswith("_ratio")
            and key
            not in {
                "rainfall_load_ratio",
                "wind_load_ratio",
            }
        )
        for event in baseline
    ]
    changed_values = [
        next(
            value
            for key, value in event.payload.items()
            if key.endswith("_ratio")
            and key
            not in {
                "rainfall_load_ratio",
                "wind_load_ratio",
            }
        )
        for event in outputs
    ]
    assert changed_values != baseline_values
    assert all(0.0 <= value <= 1.0 for value in changed_values)


def test_wrong_area_uncommitted_or_non_hazard_inputs_fail_closed() -> None:
    _, _, ledger, _, observation, profile = _setup()

    wrong_area = RegionalImpactProfile.from_mapping(
        {
            **_load(PROFILE_FIXTURE),
            "area": "area:other",
            "profile_ref": "regional-impact-profile:synthetic-other",
        }
    )
    with pytest.raises(CausalContractError, match="area does not match"):
        derive_regional_pressure_events(
            observation,
            ledger=ledger,
            profile=wrong_area,
        )

    with pytest.raises(CausalContractError, match="requires a committed"):
        derive_regional_pressure_events(
            Event(
                observation.type,
                observation.payload,
                observation.source,
                observation.category,
            ),
            ledger=ledger,
            profile=profile,
        )

    with pytest.raises(
        CausalContractError,
        match="requires HazardObservationRecorded",
    ):
        derive_regional_pressure_events(
            Event(
                "PolicyPublicationObserved",
                observation.payload,
                observation.source,
                observation.category,
                event_id=observation.event_id,
            ),
            ledger=ledger,
            profile=profile,
        )


def test_external_driver_graph_does_not_declare_engine_model_source() -> None:
    graph = _load(GRAPH_FIXTURE)
    assert "source:regional-impact-model" not in {
        source["source_ref"] for source in graph["sources"]
    }
    assert all(source["kind"] != "model" for source in graph["sources"])


def test_layered_ablation_keeps_concrete_state_owner_gated() -> None:
    _, _, ledger, bus, observation, profile = _setup()
    concrete_state = {
        "inventory": 24,
        "workforce": 8,
        "appointment_capacity": 6,
    }
    baseline = dict(concrete_state)

    disabled = RegionalImpactLayers(
        macro_enabled=False,
        meso_enabled=False,
    )
    assert (
        derive_regional_drivers_for_layers(
            observation,
            ledger=ledger,
            profile=profile,
            layers=disabled,
        )
        == ()
    )
    assert concrete_state == baseline

    macro_only = RegionalImpactLayers(
        macro_enabled=True,
        meso_enabled=False,
    )
    outputs = derive_regional_drivers_for_layers(
        observation,
        ledger=ledger,
        profile=profile,
        layers=macro_only,
    )
    assert {event.type for event in outputs} == {
        SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
    }
    assert concrete_state == baseline

    committed = []
    for output in outputs:
        event = bus.publish(output)
        ledger.append_committed(event)
        committed.append(event)
    assert (
        dispatch_regional_drivers_if_enabled(
            tuple(committed),
            layers=macro_only,
            owner=None,
        )
        == ()
    )
    assert concrete_state == baseline

    class ProbeMesoOwner:
        owner_ref = "meso-owner:test-domain-state"
        regional_driver_event_types = tuple(
            sorted(
                {
                    SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,
                    SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                    SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
                }
            )
        )

        def apply_regional_drivers(self, events):
            assert all(event.event_id for event in events)
            concrete_state.update(
                inventory=23,
                workforce=7,
                appointment_capacity=5,
            )
            return ({"owner_ref": self.owner_ref, "applied": len(events)},)

    receipts = dispatch_regional_drivers_if_enabled(
        tuple(committed),
        layers=RegionalImpactLayers(
            macro_enabled=True,
            meso_enabled=True,
        ),
        owner=ProbeMesoOwner(),
    )
    assert receipts == ({"owner_ref": "meso-owner:test-domain-state", "applied": 3},)
    assert concrete_state != baseline


def test_meso_layer_fails_closed_without_macro_or_committed_owner_input() -> None:
    with pytest.raises(CausalContractError, match="requires macro drivers"):
        RegionalImpactLayers(macro_enabled=False, meso_enabled=True)

    _, _, ledger, _, observation, profile = _setup()
    outputs = derive_regional_drivers_for_layers(
        observation,
        ledger=ledger,
        profile=profile,
        layers=RegionalImpactLayers(True, False),
    )
    with pytest.raises(CausalContractError, match="registered domain owner"):
        dispatch_regional_drivers_if_enabled(
            outputs,
            layers=RegionalImpactLayers(True, True),
            owner=None,
        )
