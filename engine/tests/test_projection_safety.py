from __future__ import annotations

from pathlib import Path

import pytest

from lifeworld.core.events import ENGINE_VERSION, WorldEvents
from lifeworld.core.world import World
from lifeworld.kernel import BindingCompileError
from lifeworld.kernel.projection_safety import (
    contains_engine_internal_projection_key,
)


ROOT = Path(__file__).resolve().parents[1]


def _binding() -> dict:
    return {
        "engine_version": ENGINE_VERSION,
        "schema_id": "lifeworld.operating-signal-binding",
        "binding_id": "binding:projection-safety",
        "consumer": {
            "kind": "actor_policy",
            "ref": "actor:test",
            "organization_ref": None,
            "institution_ref": None,
            "policy_ref": None,
        },
        "sources": [
            {
                "source_systems": ["environment"],
                "event_types": [WorldEvents.WEATHER_CHANGED],
                "event_categories": ["world"],
                "payload_schema_ids": ["lifeworld.event.weather-changed"],
            }
        ],
        "scope": {
            "mode": "explicit",
            "area_refs": ["east"],
            "jurisdiction_refs": [],
            "organization_refs": [],
            "institution_refs": [],
            "subject_refs": [],
            "route_refs": [],
            "resource_patterns": [],
            "derive": [],
            "predicates": [],
        },
        "access": {
            "purpose": "weather-awareness",
            "classification_ceiling": "public",
            "required_role_refs": [],
            "required_authority_permissions": [],
        },
        "delivery": {
            "mode": "trigger",
            "delay_sec": 0,
            "ttl_sec": 3600,
            "debounce_sec": 0,
            "aggregation": {
                "kind": "none",
                "window_sec": None,
                "group_by_paths": [],
                "value_path": None,
            },
        },
        "projection": {
            "transform_id": "projection.event-payload",
            "output_schema_id": "lifeworld.view.weather",
            "target_view_key": "weather_view",
            "field_allowlist": ["area", "condition", "temp_c"],
            "field_denylist": [],
        },
        "lifecycle": {
            "enabled": True,
            "active_from_sec": 0,
            "active_until_sec": None,
        },
        "provenance": {
            "declared_by": "task_package",
            "source_package_ref": "task:test",
            "reason": "projection safety regression",
        },
    }


def test_observation_boundary_strips_causal_internals_and_restore_fails_closed():
    world = World()
    projections = world.kernel.projections
    projections.publish_observation(
        consumer_id="consumer:test",
        actor_id="actor:test",
        topic="regional_mobility",
        payload={
            "area": "area:xihe",
            "capacity_ratio": 0.61,
            "causal_graph_ref": "causal-graph:hidden",
            "causal_node_ref": "causal-node:hidden",
            "root_causal_node_refs": ["causal-node:hidden"],
            "parent_causal_node_refs": ["causal-node:hidden"],
            "causal_correlation_refs": ["causal-correlation:hidden"],
            "source_ref": "source:hidden-causal-owner",
            "causal_derivation": {"producer_process_ref": "process:hidden"},
            "driver_observation_refs": ["observation:hidden"],
            "nested": {
                "scenario_premise": {"premise_ref": "scenario-premise:hidden"},
                "ordinary_source": {"source_ref": "source:public-information"},
            },
        },
        source_id="regional-channel",
    )
    projections.deliver_due(world.clock.seconds())

    row = projections.inbox("consumer:test")[0]
    assert row["area"] == "area:xihe"
    assert row["capacity_ratio"] == 0.61
    assert row["nested"] == {
        "ordinary_source": {"source_ref": "source:public-information"}
    }
    assert "source_ref" not in row
    assert not contains_engine_internal_projection_key(row)

    malformed = projections.snapshot()
    malformed["inboxes"]["consumer:test"][0]["payload"]["external_driver_plans"] = [
        {"graph_ref": "causal-graph:hidden"}
    ]
    with pytest.raises(BindingCompileError, match="engine-internal fields"):
        World().kernel.projections.restore(malformed)


@pytest.mark.parametrize(
    "variant",
    ["predicate", "group", "value", "target", "allowlist"],
)
def test_binding_cannot_condition_on_or_project_engine_internals(variant: str):
    declaration = _binding()
    if variant == "predicate":
        declaration["scope"]["predicates"] = [
            {
                "path": "payload.causal_graph_ref",
                "operator": "eq",
                "value": "causal-graph:hidden",
            }
        ]
    elif variant == "group":
        declaration["delivery"]["aggregation"]["group_by_paths"] = [
            "payload.causal_node_ref"
        ]
    elif variant == "value":
        declaration["delivery"]["aggregation"].update(
            {
                "kind": "sum",
                "value_path": "payload.causal_derivation",
            }
        )
    elif variant == "target":
        declaration["projection"]["target_view_key"] = "scenario_premise"
    else:
        declaration["projection"]["field_allowlist"].append("parent_causal_node_refs")

    with pytest.raises(BindingCompileError, match="engine-internal"):
        World().kernel.projections.install_binding(
            declaration,
            consumer_id="consumer:test",
            actor_id="actor:test",
        )
