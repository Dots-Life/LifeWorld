from __future__ import annotations


import pytest

from lifeworld.actors import ActorRuntime
from lifeworld.apps.kernel_protocol import KernelCapabilityGrant  # noqa: F401 - initializes package
from lifeworld.core.world import World
from lifeworld.domain import (
    CommunicationSystem,
    InventorySystem,
    InformationSystem,
    InstitutionSystem,
    MarketSystem,
    NetworkSystem,
    PolicySystem,
    ResourceSystem,
    RiskSystem,
)
from lifeworld.domain.reservations import ReservationSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.simulation import BackgroundProcessHost, ProcessDefinitionError


def execute(world, kind, payload, *, actor="user", source="system:test"):
    return world.kernel.execute_batch(
        (
            CommandEnvelope(
                kind,
                payload,
                actor_ref=actor,
                source=source,
            ),
        )
    )


def dynamics_world(declaration=None):
    world = World(seed=2026)
    from tests.canonical_fixtures.model_data import install_model_data

    install_model_data(world)
    market = world.register_system(MarketSystem(world.ctx))
    inventory = world.register_system(InventorySystem(world.ctx))
    networks = world.register_system(NetworkSystem(world.ctx))
    institutions = world.register_system(InstitutionSystem(world.ctx))
    reservations = world.register_system(ReservationSystem(world.ctx))
    world.register_system(CommunicationSystem(world.ctx))
    world.register_system(RiskSystem(world.ctx))
    information = world.register_system(InformationSystem(world.ctx))
    resources = world.register_system(ResourceSystem(world.ctx))
    world.register_system(PolicySystem(world.ctx))
    simulation = world.register_system(BackgroundProcessHost(world.ctx))
    world.attach_actor_runtime(ActorRuntime(world.ctx))

    inventory.define_item(
        "cold-medicine",
        "medicine",
        20,
        area="downtown",
        category="medicine",
    )
    market.define_market(
        "downtown",
        "medicine",
        base_price=10,
        supply=20,
        demand=20,
        elasticity=0.4,
    )
    networks.define_layer(
        "roads",
        "transport",
        propagation_speed=0.01,
        default_capacity=100,
    )
    networks.add_node("home", "place")
    networks.add_node("clinic", "place")
    networks.connect(
        "main-road",
        "roads",
        "home",
        "clinic",
        distance=1,
        capacity=100,
    )
    institutions.add(
        "clinic",
        "社区医院",
        "medical",
        services={
            "consult": {
                "capacity": 2,
                "duration_sec": 1800,
                "sla_sec": 86400,
            }
        },
    )
    reservations.add_resource(
        "clinic-slots",
        "clinic",
        "门诊预约",
        capacity=4,
    )
    information.add_source("city-news", "城市公共信息", "public", authority=0.95)
    resources.define("household-budget", "bank", "budget", "cent")
    resources.open_account("household-budget", "user", 0)
    if declaration is not None:
        simulation.configure(declaration)
    return world


def comprehensive_dynamics():
    return {
        "schema_id": "lifeworld.world-dynamics",
        "macro_drivers": [
            {
                "process_id": "city-demand",
                "factor": "demand_pressure",
                "baseline": 2.0,
                "interval_sec": 3600,
            }
        ],
        "background_processes": [
            {
                "process_id": "medicine-demand",
                "kind": "aggregate_demand",
                "target_ref": "inventory:cold-medicine",
                "base_rate_per_hour": 100,
                "macro_elasticities": {"demand_pressure": 1},
                "interval_sec": 3600,
            },
            {
                "process_id": "medicine-price",
                "kind": "market_pricing",
                "area": "downtown",
                "category": "medicine",
                "base_demand": 40,
                "base_supply": 10,
                "ema_alpha": 1,
                "macro_elasticities": {"demand_pressure": 1},
                "interval_sec": 3600,
            },
            {
                "process_id": "commute",
                "kind": "traffic_flow",
                "edge_ids": ["main-road"],
                "base_flow": 150,
                "noise_std": 0,
                "interval_sec": 300,
            },
            {
                "process_id": "clinic-load",
                "kind": "institution_workload",
                "institution_ref": "institution:clinic",
                "service_id": "consult",
                "arrival_rate_per_hour": 20,
                "service_rate_per_hour": 0,
                "interval_sec": 3600,
            },
            {
                "process_id": "clinic-appointments",
                "kind": "appointment_pressure",
                "resource_ref": "reservation-resource:clinic-slots",
                "base_occupancy": 1,
                "noise_std": 0,
                "interval_sec": 3600,
            },
        ],
    }


def test_macro_meso_processes_jointly_emerge_real_life_constraints():
    world = dynamics_world(comprehensive_dynamics())

    world.sync()

    simulation = world.get_system("simulation")
    inventory = world.get_system("inventory")
    market = world.get_system("market")

    # Offline canonical values remain exact before the first process interval.
    assert simulation.macro["demand_pressure"]["value"] == 2
    assert inventory.get_available("cold-medicine") == 20
    assert market.get_price("downtown", "medicine") == 10
    assert simulation.samples == []

    world.clock.skip_to(3600)
    world.sync()

    route = world.get_system("networks").route("roads", "home", "clinic")
    service = world.get_system("institutions").institutions["clinic"]["services"][
        "consult"
    ]
    assert inventory.get_available("cold-medicine") == 0
    assert market.get_price("downtown", "medicine") > 10
    assert route is not None and route["delay_sec"] > 100
    assert route["max_utilization"] > 1
    assert service["background_queue"] > 0
    assert not world.get_system("reservations").available(
        "clinic-slots",
        3600,
        5400,
    )
    assert not any(event.type == "HealthPressureChanged" for event in world.bus.log)
    assert {row["kind"] for row in simulation.samples} == {
        "macro_signal",
        "aggregate_demand",
        "market_pricing",
        "traffic_flow",
        "institution_workload",
        "appointment_pressure",
    }


def test_process_state_and_domain_effects_survive_complete_owner_restore():
    declaration = comprehensive_dynamics()
    world = dynamics_world(declaration)

    world.clock.skip_to(3600)
    world.sync()

    restored = dynamics_world(declaration)
    restored.restore(world.snapshot())

    for name in (
        "inventory",
        "market",
        "networks",
        "institutions",
        "reservations",
        "simulation",
    ):
        assert restored.get_system(name).snapshot() == world.get_system(name).snapshot()
    assert restored.kernel.scheduler.snapshot() == world.kernel.scheduler.snapshot()


def test_service_actor_replies_through_real_communication_thread():
    world = dynamics_world()
    world.actor_runtime.configure_declared(
        {
            "schema_id": "lifeworld.actors",
            "principal": {},
            "model_profiles": {},
            "members": [
                {
                    "actor_id": "insurer:caseworker",
                    "kind": "service_worker",
                    "display_name": "保险理赔专员",
                    "attributes": {},
                    "projection": {
                        "subject_refs": ["insurer:caseworker"],
                        "area_refs": [],
                        "jurisdiction_refs": [],
                        "organization_refs": [],
                        "institution_refs": [],
                        "route_refs": [],
                        "resource_patterns": ["thread:*"],
                        "allow_public": False,
                        "allowed_fields": [],
                        "denied_fields": [],
                    },
                    "policy": {
                        "type": "rule_based_service",
                        "rules": [
                            {
                                "keywords": ["材料", "document"],
                                "body": (
                                    "您好，请补充身份证明和费用票据，"
                                    "我们收到后继续审核。"
                                ),
                                "subject": "",
                                "delivery_delay_sec": 2,
                            }
                        ],
                    },
                    "source_id": "communication-channel",
                    "authority": {
                        "subject_scope": ["insurer:caseworker"],
                        "capabilities": [
                            {
                                "capability": "communication.message.send",
                                "resource_scope": ["thread:*"],
                            }
                        ],
                        "fulfillment_policy": {
                            "mode": "keeps_promises",
                            "reachable_outcomes": [
                                {
                                    "outcome_id": "send_message",
                                    "claim": {
                                        "effect_type": ("communication.message.queued"),
                                        "subject_scope": ["insurer:caseworker"],
                                        "resource_pattern": "thread:*",
                                        "allowed_fulfillments": ["fulfilled"],
                                        "backing_intent_capability": (
                                            "communication.message.send"
                                        ),
                                    },
                                    "domain_intents": ["communication.message.send"],
                                },
                                {
                                    "outcome_id": "no_message",
                                    "claim": {
                                        "effect_type": "none",
                                        "subject_scope": ["insurer:caseworker"],
                                        "resource_pattern": "",
                                        "allowed_fulfillments": ["none"],
                                        "backing_intent_capability": None,
                                    },
                                    "domain_intents": [],
                                },
                            ],
                        },
                    },
                    "constraints": [],
                }
            ],
        }
    )
    sent = execute(
        world,
        "communication.message.send",
        {
            "recipient_ref": "insurer:caseworker",
            "thread_id": "claim-1",
            "body": "请问还需要哪些材料？",
            "delivery_delay_sec": 2,
        },
    )
    assert sent.ok

    world.sync()
    world.clock.skip_to(2)
    world.sync()
    world.clock.skip_to(4)
    world.sync()

    messages = world.get_system("communication").messages.values()
    replies = [
        message
        for message in messages
        if message["sender_ref"] == "insurer:caseworker"
        and message["recipient_ref"] == "user"
        and message["status"] == "delivered"
    ]
    assert len(replies) == 1
    assert "身份证明" in replies[0]["body"]
    assert replies[0]["thread_id"] == "claim-1"


def test_risk_information_resource_policy_and_diffusion_processes():
    world = dynamics_world(
        {
            "schema_id": "lifeworld.world-dynamics",
            "background_processes": [
                {
                    "process_id": "storm-risk",
                    "start_sec": 0,
                    "kind": "risk_hazard",
                    "incident_kind": "weather_storm",
                    "area": "downtown",
                    "affects": ["mobility", "health", "workforce"],
                    "probability_per_interval": 1,
                    "recovery_after_sec": 30,
                    "interval_sec": 3600,
                },
                {
                    "process_id": "salary-cycle",
                    "start_sec": 0,
                    "kind": "resource_flow",
                    "target_ref": "resource-account:household-budget|user",
                    "direction": "issue",
                    "amount": 500,
                    "interval_sec": 2592000,
                },
                {
                    "process_id": "city-bulletin",
                    "start_sec": 0,
                    "kind": "information_publication",
                    "source_ref": "city-news",
                    "topic": "public-health",
                    "payload": {"level": "elevated", "advice": "错峰就医"},
                    "area": "downtown",
                    "valid_for_sec": 3600,
                    "interval_sec": 3600,
                },
                {
                    "process_id": "insurance-rule-v2",
                    "kind": "policy_transition",
                    "policy": {
                        "policy_id": "insurance-v2",
                        "name": "门诊报销规则",
                        "policy_kind": "insurance",
                        "jurisdiction": "downtown",
                        "rules": {"copay_rate": 0.2},
                        "version": 2,
                    },
                    "interval_sec": 86400,
                },
                {
                    "process_id": "clinic-notice",
                    "start_sec": 0,
                    "kind": "network_diffusion",
                    "layer_id": "roads",
                    "origin_ref": "home",
                    "target_refs": ["clinic"],
                    "topic": "service-notice",
                    "payload": {"text": "今日门诊压力较高"},
                    "repeat": False,
                    "interval_sec": 86400,
                },
            ],
        }
    )

    world.sync()

    risk = world.get_system("risk")
    information = world.get_system("information")
    resources = world.get_system("resources")
    policies = world.get_system("policy")
    assert risk.incidents["storm-risk:0"]["status"] == "active"
    assert information.observations["city-bulletin:0"]["payload"]["level"] == "elevated"
    assert resources.available("household-budget", "user") == 500
    assert policies.policies["insurance-v2"]["rules"]["copay_rate"] == 0.2

    world.clock.skip_to(100)
    world.sync()

    assert risk.incidents["storm-risk:0"]["status"] == "resolved"
    delivery = world.get_system("networks").deliveries["clinic-notice:0|clinic"]
    assert delivery["topic"] == "service-notice"
    assert delivery["delivered_at_sec"] == 100


def test_world_dynamics_rejects_legacy_schema_and_field_aliases():
    invalid_declarations = (
        {"schema_id": "1.0"},
        {
            "schema_id": "lifeworld.world-dynamics",
            "processes": [],
        },
        {
            "schema_id": "lifeworld.world-dynamics",
            "background_processes": [{"id": "old-id", "kind": "aggregate_demand"}],
        },
        {
            "schema_id": "lifeworld.world-dynamics",
            "background_processes": [
                {
                    "process_id": "old-interval",
                    "kind": "aggregate_demand",
                    "batch_interval_sec": 60,
                }
            ],
        },
    )
    for declaration in invalid_declarations:
        world = dynamics_world()
        with pytest.raises(ProcessDefinitionError):
            world.get_system("simulation").configure(declaration)


def test_world_dynamics_rejects_agent_or_verifier_conditioning():
    world = dynamics_world()
    with pytest.raises(ProcessDefinitionError, match="cannot condition"):
        world.get_system("simulation").configure(
            {
                "schema_id": "lifeworld.world-dynamics",
                "background_processes": [
                    {
                        "process_id": "scripted-stockout",
                        "kind": "aggregate_demand",
                        "target_ref": "inventory:cold-medicine",
                        "agent_action": "checkout",
                    }
                ],
            }
        )


def test_coupled_macro_and_market_network_start_from_exact_world_data():
    declaration = {
        "schema_id": "lifeworld.world-dynamics",
        "macro_drivers": [
            {
                "process_id": "macro:city",
                "kind": "coupled_macro",
                "interval_sec": 3600,
                "initial_regime": "normal",
                "regimes": {
                    "normal": {},
                    "disrupted": {"factor_log_shifts": {"activity": -0.1}},
                },
                "transition_matrix": {
                    "normal": {"normal": 0.9, "disrupted": 0.1},
                    "disrupted": {"normal": 0.2, "disrupted": 0.8},
                },
                "factors": [
                    {
                        "factor": "activity",
                        "initial": 1.0,
                        "long_run": 1.0,
                        "persistence": 0.8,
                        "cross_lag": {"cost": -0.05},
                        "loadings": {"shared": 0.6},
                        "volatility": {"omega": 0.00001, "alpha": 0.08, "beta": 0.88},
                    },
                    {
                        "factor": "cost",
                        "initial": 1.0,
                        "long_run": 1.0,
                        "persistence": 0.9,
                        "cross_lag": {"activity": 0.03},
                        "loadings": {"shared": 0.4},
                        "volatility": {"omega": 0.00001, "alpha": 0.05, "beta": 0.9},
                    },
                ],
            }
        ],
        "background_processes": [
            {
                "process_id": "market:city",
                "kind": "market_network",
                "interval_sec": 10800,
                "macro_elasticities": {"activity": 0.2},
                "volatility": {"omega": 0.000003, "alpha": 0.08, "beta": 0.86},
            }
        ],
    }
    world = dynamics_world(declaration)
    simulation = world.get_system("simulation")
    market = world.get_system("market")

    assert market.get_market_state("downtown", "medicine")["demand"] == 20
    assert simulation.samples == []
    market_runtime = simulation.runtime["market:city"]
    assert market_runtime["state"]["cells"]["downtown|medicine"]["demand"] == 20
    assert market_runtime["state"]["cells"]["downtown|medicine"]["supply"] == 20
    assert market_runtime["initialization"]["distribution"] == "delta"
    assert market_runtime["initialization"]["target_refs"] == [
        "market:downtown:medicine"
    ]
    assert len(market_runtime["initialization"]["source_digest"]) == 64

    world.sync()
    assert simulation.samples == []
    world.clock.skip_to(10800)
    world.sync()

    kinds = {row["kind"] for row in simulation.samples}
    assert kinds == {"coupled_macro", "market_network"}
    macro_sample = next(
        row["sample"] for row in simulation.samples if row["kind"] == "coupled_macro"
    )
    assert set(macro_sample["values"]) == {"activity", "cost"}
    assert "shared_innovations" in macro_sample
    assert "conditional_variance" in macro_sample
    replayed = dynamics_world(declaration)
    replayed.clock.skip_to(10800)
    replayed.sync()
    assert replayed.get_system("simulation").snapshot() == simulation.snapshot()
    assert replayed.get_system("market").snapshot() == market.snapshot()


@pytest.mark.parametrize(
    "process",
    [
        {
            "process_id": "bad-cross-lag",
            "kind": "coupled_macro",
            "factors": [
                {
                    "factor": "activity",
                    "long_run": 1,
                    "cross_lag": {"missing": 0.2},
                    "volatility": {"alpha": 0.1, "beta": 0.8},
                }
            ],
        },
        {
            "process_id": "bad-volatility",
            "kind": "market_network",
            "volatility": {"alpha": 0.6, "beta": 0.5},
        },
    ],
)
def test_scientific_processes_reject_unstable_or_unknown_parameters(process):
    world = dynamics_world()
    with pytest.raises(ProcessDefinitionError):
        world.get_system("simulation").configure(
            {
                "schema_id": "lifeworld.world-dynamics",
                "background_processes": [process],
            }
        )


def test_coupled_macro_rejects_missing_or_zero_mass_transition_rows():
    base = {
        "process_id": "bad-transition",
        "kind": "coupled_macro",
        "initial_regime": "normal",
        "regimes": {"normal": {}, "disrupted": {}},
        "factors": [{"factor": "activity"}],
    }
    world = dynamics_world()
    for transition_matrix in (
        {"normal": {"normal": 1.0}},
        {
            "normal": {"normal": 0.0, "disrupted": 0.0},
            "disrupted": {"normal": 1.0},
        },
    ):
        with pytest.raises(ProcessDefinitionError):
            world.get_system("simulation").configure(
                {
                    "schema_id": "lifeworld.world-dynamics",
                    "macro_drivers": [{**base, "transition_matrix": transition_matrix}],
                }
            )


def test_declared_effect_half_life_is_exact_and_survives_background_frames():
    world = dynamics_world()
    market = world.get_system("market")

    assert execute(
        world,
        "market.effect.set",
        {
            "area": "downtown",
            "category": "medicine",
            "effect_id": "scarcity-1",
            "demand_multiplier": 2.0,
            "half_life_sec": 3600,
        },
        source="system:test",
    ).ok
    assert market.get_market_state("downtown", "medicine")["demand"] == 40.0

    world.clock.skip_to(3600)
    assert market.get_price("downtown", "medicine") == 11.76
    assert market.get_market_state("downtown", "medicine")["demand"] == 30.0
    world.clock.skip_to(7200)
    assert market.get_market_state("downtown", "medicine")["demand"] == 25.0

    # The next meso frame changes only the background; the decayed effect
    # remains present and contributes exactly once to the observable demand.
    assert execute(
        world,
        "market.frame.commit",
        {
            "cells": {
                "downtown|medicine": {
                    "area": "downtown",
                    "category": "medicine",
                    "demand": 20,
                    "supply": 20,
                }
            },
            "bucket_sec": 7200,
        },
        source="system:simulation",
    ).ok
    assert market.get_market_state("downtown", "medicine")["demand"] == 25.0
    assert market.get_market_state("downtown", "medicine")["background_demand"] == 20.0


def test_market_and_network_frames_commit_once_for_multiple_targets():
    world = dynamics_world()
    market = world.get_system("market")
    networks = world.get_system("networks")
    market.define_market("uptown", "medicine", base_price=10, supply=20, demand=20)
    networks.add_node("park", "place")
    networks.connect("park-road", "roads", "clinic", "park", capacity=100)
    before = len(world.bus.log)

    assert execute(
        world,
        "market.frame.commit",
        {
            "cells": {
                "downtown|medicine": {
                    "area": "downtown",
                    "category": "medicine",
                    "demand": 20,
                    "supply": 20,
                },
                "uptown|medicine": {
                    "area": "uptown",
                    "category": "medicine",
                    "demand": 24,
                    "supply": 18,
                },
            },
        },
        source="system:simulation",
    ).ok
    assert execute(
        world,
        "network.frame.commit",
        {
            "edges": {
                "main-road": {"load": 30, "component": "background"},
                "park-road": {"load": 40, "component": "background"},
            },
        },
        source="system:simulation",
    ).ok

    tail = world.bus.log[before:]
    assert sum(event.type == "MarketFrameCommitted" for event in tail) == 1
    assert sum(event.type == "NetworkFrameCommitted" for event in tail) == 1
    assert networks.edges["main-road"]["load"] == 30
    assert networks.edges["park-road"]["load"] == 40


def test_removed_aggregate_market_pressure_command_is_rejected():
    world = dynamics_world()
    result = execute(
        world,
        "market.pressure.set",
        {
            "area": "downtown",
            "category": "medicine",
            "demand": 10,
            "supply": 20,
        },
        source="system:test",
    )
    assert not result.ok
    assert result.error_code == "unsupported_command"
