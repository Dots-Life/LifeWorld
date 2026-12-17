from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from scripts.generate_event_catalog import build_catalog

from lifeworld.core.events import (
    CATEGORY_WORLD,
    ENGINE_VERSION,
    Event,
    SystemEvents,
    UserEvents,
    WorldEvents,
)
from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.domain import (
    InstitutionSystem,
    InventorySystem,
    MarketSystem,
    OrganizationSystem,
    PolicySystem,
    RiskSystem,
)
from lifeworld.kernel import BindingCompileError, CommandEnvelope
from lifeworld.core.event_contracts import (
    AudienceContract,
    CAUSAL_ROLE_DERIVED_ONLY,
    CAUSAL_ROLE_INTERNAL,
    CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
    EventContract,
    EventContractError,
    EventContractRegistry,
    PayloadSchema,
)
from lifeworld.task_package import build_task_world, compile_task_package
from lifeworld.simulation.processes import (
    ProcessDefinitionError,
    ProcessSpec,
)


def _publish_plan(
    world: World,
    event_type: str,
    payload: dict,
    *,
    source: str = "task:world",
):
    return world.kernel.execute_batch(
        (
            CommandEnvelope(
                "kernel.publish_event",
                {
                    "event_type": event_type,
                    "payload": payload,
                    "source": source,
                    "category": CATEGORY_WORLD,
                },
                source=source,
                aggregate_ref=f"root:{event_type}",
            ),
        )
    )


def _binding(
    *,
    event_type: str = WorldEvents.WEATHER_CHANGED,
    source_system: str = "environment",
    aggregation: dict | None = None,
) -> dict:
    return {
        "engine_version": ENGINE_VERSION,
        "schema_id": "lifeworld.operating-signal-binding",
        "binding_id": "binding:test-weather",
        "consumer": {
            "kind": "actor_policy",
            "ref": "actor:test",
            "organization_ref": None,
            "institution_ref": None,
            "policy_ref": None,
        },
        "sources": [
            {
                "source_systems": [source_system],
                "event_types": [event_type],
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
            "aggregation": aggregation
            or {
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
            "reason": "regression test",
        },
    }


def test_every_namespaced_event_is_registered_with_a_nonempty_payload_schema():
    world = World()
    for namespace in (WorldEvents, SystemEvents, UserEvents):
        for name, event_type in vars(namespace).items():
            if name.isupper() and isinstance(event_type, str):
                contract = world.event_contracts.require(event_type)
                assert contract.payload_schema.properties
    assert all(
        contract.payload_schema.properties
        for contract in world.event_contracts.catalog()
    )


def test_event_catalog_exposes_runtime_enum_and_nonempty_constraints():
    catalog = build_catalog()
    events = {row["event_type"]: row for row in catalog["events"]}
    weather = events[WorldEvents.WEATHER_CHANGED]["payload_schema"]["properties"]

    assert weather["condition"]["enum"] == [
        "clear",
        "rain",
        "storm",
        "heat",
        "snow",
        "fog",
        "wind",
    ]
    assert weather["severity"]["enum"] == [
        "normal",
        "low",
        "medium",
        "high",
        "critical",
    ]
    assert weather["area"]["minLength"] == 1
    assert weather["impact_scope"]["enum"] == [
        "local",
        "community",
        "district",
        "city",
        "province",
        "national",
    ]


def test_builtin_contracts_are_sealed_and_projectable_extensions_are_closed():
    world = World()

    with pytest.raises(EventContractError, match="sealed"):
        world.event_contracts.register_internal(
            WorldEvents.WEATHER_CHANGED,
            required=("area",),
            properties={"area": ("string",)},
            categories=("world",),
            producer_systems=("environment",),
            consumer_systems=(),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )

    with pytest.raises(EventContractError, match="closed payload schema"):
        world.event_contracts.register(
            EventContract(
                "UnsafeExtensionSignal",
                PayloadSchema(
                    "lifeworld.event.unsafe-extension-signal",
                    properties={"value": ("number",)},
                    allow_extra=True,
                ),
                ("system",),
                producer_systems=("extension",),
                consumer_systems=(),
                causal_role=CAUSAL_ROLE_INTERNAL,
                projectable=True,
                audience=AudienceContract(),
            )
        )


def test_extension_contract_boundary_rejects_coercion_and_tuple_arrays():
    registry = EventContractRegistry()
    with pytest.raises(EventContractError, match="producer_systems"):
        registry.register_internal(
            "StrictExtensionSignal",
            required=("items",),
            properties={"items": ("array",)},
            categories=("system",),
            producer_systems=["extension"],
            consumer_systems=(),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )

    registry.register_internal(
        "StrictExtensionSignal",
        required=("items",),
        properties={"items": ("array",)},
        categories=("system",),
        producer_systems=("extension",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    with pytest.raises(EventContractError, match="field 'items' must be array"):
        registry.normalize(
            Event(
                "StrictExtensionSignal",
                {"items": ("not", "json-array")},
                source="system:extension",
            )
        )


def test_canonical_assembly_matches_exact_consumers_and_ignores_wildcard():
    world = register_canonical_systems(World())
    subscriptions = world.bus.subscription_owners()
    assert subscriptions["CommunicationMessageQueued"] == ("communication",)

    subscriptions["CommunicationMessageQueued"] = ()
    subscriptions["*"] = tuple(sorted({*subscriptions.get("*", ()), "communication"}))
    with pytest.raises(EventContractError, match="bound consumers"):
        world.event_contracts.validate_assembly(
            system_names=tuple(sorted(world.systems)),
            command_producers=world.kernel.registry.command_producers(),
            subscription_owners=subscriptions,
        )


def test_event_payload_rejects_non_finite_json_numbers():
    with pytest.raises(ValueError, match="JSON-serializable"):
        Event("AnyEvent", {"value": float("nan")})


def test_unknown_internal_event_is_rejected_without_faulting_world():
    world = World()
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "kernel.publish_event",
                {
                    "event_type": "UnregisteredInternalFact",
                    "payload": {"value": 1},
                    "source": "app:test",
                    "category": "system",
                },
                source="app:test",
            ),
        )
    )

    assert not result.ok
    assert result.error_code == "invalid_event_contract"
    assert world.kernel.status == "RUNNING"
    assert world.kernel.event_store.events() == ()


def test_command_events_are_stamped_by_the_owning_system():
    world = World()
    inventory = world.register_system(InventorySystem(world.ctx))
    inventory.define_item("item:milk", "product", 10, area="east", category="food")

    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "inventory.background.consume",
                {
                    "entity_id": "item:milk",
                    "quantity": 1,
                    "process_id": "test",
                },
                source="app:shop",
                aggregate_ref="inventory:item:milk",
            ),
        )
    )

    assert result.ok
    assert world.kernel.event_store.events()[-1]["source"] == "system:inventory"


def test_task_process_parser_rejects_legacy_event_authoring():
    with pytest.raises(ProcessDefinitionError, match="root_event is removed"):
        ProcessSpec.from_dict(
            {
                "process_id": "city:supply-shock",
                "kind": "root_event",
                "interval_sec": 3600,
                "start_sec": 0,
                "event_type": WorldEvents.SUPPLY_SHOCK,
                "payload": {"area": "east", "category": "food"},
            }
        )


def test_causal_role_catalog_is_authoritative_and_invalid_payload_is_rejected():
    world = World()

    assert set(
        world.event_contracts.event_types_for_causal_role(
            CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY
        )
    ) == {
        WorldEvents.HAZARD_OBSERVATION_RECORDED,
        WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED,
        WorldEvents.POLICY_PUBLICATION_OBSERVED,
        WorldEvents.TRAFFIC_ACCIDENT_REPORTED,
    }
    assert (
        world.event_contracts.causal_role(WorldEvents.WEATHER_CHANGED)
        == CAUSAL_ROLE_DERIVED_ONLY
    )

    result = _publish_plan(world, WorldEvents.WEATHER_CHANGED, {"condition": "rain"})

    assert not result.ok
    assert result.error_code == "invalid_event_contract"
    assert world.kernel.status == "RUNNING"
    assert world.kernel.event_store.events() == ()

    invalid_duration = _publish_plan(
        world,
        WorldEvents.TRAFFIC_ACCIDENT,
        {
            "area": "east",
            "disruption_ref": "accident:negative",
            "duration_min": -1,
        },
    )
    assert not invalid_duration.ok
    assert invalid_duration.error_code == "invalid_event_contract"
    assert world.kernel.status == "RUNNING"


@pytest.mark.parametrize(
    "source",
    ("task:world", "offline:archive", "system:inventory"),
)
def test_derived_event_rejects_unapproved_producers_without_faulting_world(
    source: str,
):
    world = World()

    result = _publish_plan(
        world,
        WorldEvents.WEATHER_CHANGED,
        {"area": "east", "condition": "rain"},
        source=source,
    )

    assert not result.ok
    assert result.error_code == "invalid_event_contract"
    assert world.kernel.status == "RUNNING"
    assert world.kernel.event_store.events() == ()


def test_committed_world_event_has_schema_identity_and_explicit_audience():
    world = World()
    world.publish_external_event(
        Event(
            WorldEvents.WEATHER_CHANGED,
            {
                "area": "east",
                "condition": "rain",
                "public": False,
            },
            "system:environment",
            CATEGORY_WORLD,
        )
    )

    row = world.kernel.event_store.events()[-1]
    assert row["engine_version"] == ENGINE_VERSION
    assert row["schema_id"] == "lifeworld.event.weather-changed"
    assert row["audience"]["public"] is True
    assert row["audience"]["area_refs"] == ["east"]
    assert row["audience"]["subject_refs"] == []


def test_projection_uses_persisted_audience_not_payload_field_guessing():
    world = World()
    projections = world.kernel.projections
    projections.install_actor_route(
        "consumer:east",
        "east-user",
        (WorldEvents.WEATHER_CHANGED,),
        source_id="weather-channel",
        area_refs=("east",),
    )
    projections.install_actor_route(
        "consumer:west",
        "west-user",
        (WorldEvents.WEATHER_CHANGED,),
        source_id="weather-channel",
        area_refs=("west",),
    )

    world.publish_external_event(
        Event(
            WorldEvents.WEATHER_CHANGED,
            {"area": "east", "condition": "storm", "public": False},
            "system:environment",
            CATEGORY_WORLD,
        )
    )
    projections.deliver_due(world.clock.seconds())

    assert projections.inbox("consumer:east")[0]["condition"] == "storm"
    assert projections.inbox("consumer:west") == []


def test_binding_rejects_wildcard_and_unregistered_projection_transform():
    world = World()
    wildcard = _binding()
    wildcard["sources"][0]["event_types"] = ["*"]
    with pytest.raises(BindingCompileError, match="wildcards are forbidden"):
        world.kernel.projections.install_binding(
            wildcard,
            consumer_id="consumer:test",
            actor_id="actor:test",
        )

    transform = _binding()
    transform["projection"]["transform_id"] = "projection.arbitrary-code"
    with pytest.raises(BindingCompileError, match="unknown closed projection"):
        world.kernel.projections.install_binding(
            transform,
            consumer_id="consumer:test",
            actor_id="actor:test",
        )

    wrong_producer = _binding(source_system="weather")
    with pytest.raises(BindingCompileError, match="approved producer"):
        world.kernel.projections.install_binding(
            wrong_producer,
            consumer_id="consumer:test",
            actor_id="actor:test",
        )


def test_binding_rejects_a_conflicting_second_audience_dimension():
    world = World()
    declaration = _binding()
    declaration["scope"]["organization_refs"] = ["org:expected"]
    binding = world.kernel.projections.install_binding(
        declaration,
        consumer_id="consumer:test",
        actor_id="actor:test",
    )

    assert binding._scope_matches(
        {
            "public": False,
            "area_refs": ["east"],
            "organization_refs": ["org:expected"],
        }
    )
    assert not binding._scope_matches(
        {
            "public": False,
            "area_refs": ["east"],
            "organization_refs": ["org:other"],
        }
    )


def test_binding_scopes_aggregates_and_survives_snapshot_restore():
    world = World()
    projections = world.kernel.projections
    declaration = _binding(
        aggregation={
            "kind": "average",
            "window_sec": 3600,
            "group_by_paths": ["payload.area"],
            "value_path": "payload.temp_c",
        }
    )
    projections.install_binding(
        declaration,
        consumer_id="consumer:test",
        actor_id="actor:test",
    )

    for temp_c in (20, 30):
        world.publish_external_event(
            Event(
                WorldEvents.WEATHER_CHANGED,
                {"area": "east", "condition": "clear", "temp_c": temp_c},
                "system:environment",
                CATEGORY_WORLD,
            )
        )
        projections.deliver_due(world.clock.seconds())
    world.publish_external_event(
        Event(
            WorldEvents.WEATHER_CHANGED,
            {"area": "west", "condition": "clear", "temp_c": 99},
            "system:environment",
            CATEGORY_WORLD,
        )
    )
    projections.deliver_due(world.clock.seconds())

    rows = projections.inbox("consumer:test")
    assert len(rows) == 2
    assert rows[-1]["weather_view"] == {
        "aggregation": "average",
        "value": 25.0,
        "sample_count": 2,
        "window_sec": 3600,
        "group": {"payload.area": "east"},
    }
    state = deepcopy(projections.snapshot())
    restored = World()
    restored.kernel.projections.restore(state)
    assert restored.kernel.projections.bindings()[0].binding_id == (
        "binding:test-weather"
    )
    assert (
        restored.kernel.projections.snapshot()["binding_samples"]
        == (state["binding_samples"])
    )


def test_supply_shock_and_explicit_recovery_share_one_disruption_identity():
    world = World()
    inventory = world.register_system(InventorySystem(world.ctx))
    risk = world.register_system(RiskSystem(world.ctx))
    inventory.define_item("item:milk", "product", 4, area="east", category="food")

    world.publish_external_event(
        Event(
            WorldEvents.SUPPLY_SHOCK,
            {
                "area": "east",
                "category": "food",
                "disruption_ref": "supply:1",
                "severity": "major",
            },
            "system:inventory",
            CATEGORY_WORLD,
        )
    )
    assert inventory.get_available("item:milk") == 0
    assert risk.incidents["supply_disruption:supply:1"]["status"] == "active"

    world.publish_external_event(
        Event(
            WorldEvents.SUPPLY_RECOVERED,
            {
                "area": "east",
                "category": "food",
                "disruption_ref": "supply:1",
            },
            "system:inventory",
            CATEGORY_WORLD,
        )
    )
    assert inventory.get_available("item:milk") == 4
    assert risk.incidents["supply_disruption:supply:1"]["status"] == "resolved"


def test_policy_root_emits_distinct_canonical_system_signal():
    world = World()
    policy = world.register_system(PolicySystem(world.ctx))

    world.publish_external_event(
        Event(
            WorldEvents.POLICY_CHANGED,
            {
                "kind": "visa_financial_proof",
                "name": "出境事项财力证明要求",
                "jurisdiction": "cn",
                "policy_id": "policy:visa-proof",
                "source_ref": "gazette:2026-09",
                "source": "国务院政务服务",
                "version": 2,
                "data": True,
            },
            "system:policy",
            CATEGORY_WORLD,
        )
    )

    assert policy.get_policy("visa_financial_proof") is True
    types = [row["type"] for row in world.kernel.event_store.events()]
    assert types == [WorldEvents.POLICY_CHANGED, SystemEvents.POLICY_UPDATED]
    updated = world.kernel.event_store.events()[-1]["payload"]
    assert updated["name"] == "出境事项财力证明要求"
    assert updated["policy_id"] == "policy:visa-proof"
    assert updated["jurisdiction"] == "cn"
    assert updated["source_ref"] == "gazette:2026-09"
    assert updated["source_name"] == "国务院政务服务"
    assert updated["version"] == 2


def test_organization_does_not_implicitly_create_institution():
    world = World()
    organizations = world.register_system(OrganizationSystem(world.ctx))
    institutions = world.register_system(InstitutionSystem(world.ctx))

    organizations.add("org:airline", "青禾航空", "company")
    assert institutions.institutions == {}

    institutions.add(
        "institution:ops",
        "青禾航空运行中心",
        "flight_operations",
        operator_refs=["org:airline"],
    )
    assert institutions.institutions["institution:ops"]["operator_refs"] == [
        "org:airline"
    ]


def test_checked_in_event_catalog_matches_runtime_registry():
    catalog_path = Path(__file__).parents[1] / "doc/v2.7/schemas/event-catalog.json"
    assert json.loads(catalog_path.read_text(encoding="utf-8")) == build_catalog()


def test_concert_effect_is_idempotent_and_recovers_by_event_ref_after_restore():
    world = World()
    market = world.register_system(MarketSystem(world.ctx))
    market.define_market("east", "taxi", 10.0, 10, 10, 1.0)

    start = Event(
        WorldEvents.CONCERT_SCHEDULED,
        {
            "area": "east",
            "nearby_areas": ["east"],
            "attendees": 10000,
            "event_ref": "concert:1",
        },
        "system:calendar",
        CATEGORY_WORLD,
    )
    world.publish_external_event(start)
    assert market.market["east"]["taxi"]["demand"] == 16.0

    world.publish_external_event(start)
    assert market.market["east"]["taxi"]["demand"] == 16.0

    state = deepcopy(market.snapshot())
    restored_world = World()
    restored_market = restored_world.register_system(MarketSystem(restored_world.ctx))
    restored_market.restore(state)
    restored_world.publish_external_event(
        Event(
            WorldEvents.CONCERT_ENDED,
            {
                "area": "east",
                "nearby_areas": ["east"],
                "event_ref": "concert:1",
            },
            "system:calendar",
            CATEGORY_WORLD,
        )
    )

    assert restored_market.market["east"]["taxi"]["demand"] == 10.0
    assert restored_market._concert_effects == {}
