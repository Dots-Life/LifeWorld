"""Canonical World assembly.

There is exactly one registered authority for each kind of world state. Builders
share this list so task worlds, demos, and servers cannot silently diverge.
"""

from __future__ import annotations

from .actors import ActorRuntime
from .domain import (
    AssetSystem,
    AuthoritySystem,
    CapacitySystem,
    CatalogSystem,
    CommitmentSystem,
    CommunicationSystem,
    DevelopmentSystem,
    DispatchSystem,
    EnvironmentSystem,
    FulfillmentSystem,
    GeographySystem,
    IdentitySystem,
    InformationSystem,
    InstitutionSystem,
    InventorySystem,
    MarketSystem,
    MobilitySystem,
    NetworkSystem,
    OrganizationSystem,
    PolicySystem,
    RelationshipSystem,
    ReputationSystem,
    ResourceSystem,
    RiskSystem,
    ServiceExecutionSystem,
    SpatialSystem,
    SupplyChainSystem,
    TemporalSystem,
    TrafficSystem,
    TransitSystem,
    WorkforceSystem,
    WorldDataSystem,
)
from .organization_processes import OrganizationProcessHost
from .simulation import BackgroundProcessHost

CANONICAL_SYSTEM_CLASSES = (
    WorldDataSystem,
    IdentitySystem,
    AuthoritySystem,
    RelationshipSystem,
    TemporalSystem,
    SpatialSystem,
    GeographySystem,
    NetworkSystem,
    EnvironmentSystem,
    InformationSystem,
    OrganizationSystem,
    InstitutionSystem,
    WorkforceSystem,
    ResourceSystem,
    CapacitySystem,
    PolicySystem,
    CatalogSystem,
    ReputationSystem,
    MarketSystem,
    InventorySystem,
    AssetSystem,
    DevelopmentSystem,
    CommitmentSystem,
    TrafficSystem,
    TransitSystem,
    MobilitySystem,
    RiskSystem,
    ServiceExecutionSystem,
    FulfillmentSystem,
    DispatchSystem,
    SupplyChainSystem,
    CommunicationSystem,
    OrganizationProcessHost,
    BackgroundProcessHost,
)


def register_canonical_systems(world):
    for system_class in CANONICAL_SYSTEM_CLASSES:
        world.register_system(system_class(world.ctx))
    simulation = world.get_system("simulation")
    for owner in world.systems.values():
        if getattr(owner, "regional_driver_event_types", ()):
            simulation.register_regional_owner(owner)
    from .authoring.contracts import validate_registry

    validate_registry(world.kernel.registry)
    world.business_truth.validate_complete(
        command_producers=world.kernel.registry.command_producers(),
        event_contracts=world.event_contracts,
        event_subscribers=world.bus.subscription_owners(),
    )
    world.attach_actor_runtime(ActorRuntime(world.ctx))
    world.event_contracts.validate_assembly(
        system_names=tuple(sorted(world.systems)),
        command_producers=world.kernel.registry.command_producers(),
        subscription_owners=world.bus.subscription_owners(),
    )
    return world
