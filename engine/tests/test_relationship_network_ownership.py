"""Relationship facts and network topology share a transaction, not storage."""
from copy import deepcopy

import pytest

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.domain import NetworkSystem, RelationshipSystem
from lifeworld.kernel import CommandEnvelope, CommandRejected
from lifeworld.world_data.owner_records import apply_owner_records


def relationship_world():
    world = World(seed=17)
    world.register_system(RelationshipSystem(world.ctx))
    world.register_system(NetworkSystem(world.ctx))
    return world


def execute(world, kind, payload, actor='alice'):
    return world.kernel.execute_batch((CommandEnvelope(
        kind, payload, actor_ref=actor, source='app:contacts',
    ),))


def relationship(kind='friend'):
    return {
        'relationship_id': 'alice-bob', 'subject_ref': 'alice',
        'related_ref': 'bob', 'kind': kind,
        'attributes': {'trust': 0.65, 'attention_capacity': 7},
    }


@pytest.mark.parametrize('kind,layer', [('spouse', 'family'), ('colleague', 'work'), ('friend', 'social')])
def test_relationship_fact_creates_usable_topology_owned_by_networks(kind, layer):
    world = relationship_world()
    networks = world.get_system('networks')
    networks.add_node('alice', 'person', {'display_name': 'Alice'})
    assert execute(world, 'relationship.register', relationship(kind)).ok

    route = networks.route(f'relationships:{layer}', 'alice', 'bob')
    assert route is not None
    assert route['reliability'] == 0.65
    assert networks.edges['relationship:alice-bob']['capacity'] == 7
    assert networks.nodes['alice']['attributes'] == {'display_name': 'Alice'}
    assert world.get_system('relationships').relationships['alice-bob']['active']
    facts = [event for event in world.bus.log if event.type == 'RelationshipRegistered']
    assert len(facts) == 1
    assert facts[0].source == 'system:relationships'
    assert world.bus.subscription_owners()['RelationshipRegistered'] == ('networks', 'relationships')


def test_ending_a_relationship_removes_route_and_rejects_repeated_end():
    world = relationship_world()
    assert execute(world, 'relationship.register', relationship()).ok
    unauthorized = execute(world, 'relationship.end', {'relationship_id': 'alice-bob'}, actor='eve')
    assert not unauthorized.ok
    assert unauthorized.error_code == 'relationship_forbidden'
    assert world.get_system('networks').route('relationships:social', 'alice', 'bob')

    assert execute(world, 'relationship.end', {'relationship_id': 'alice-bob'}).ok
    assert world.get_system('networks').route('relationships:social', 'alice', 'bob') is None
    assert not world.get_system('relationships').relationships['alice-bob']['active']
    repeated = execute(world, 'relationship.end', {'relationship_id': 'alice-bob'})
    assert not repeated.ok
    assert repeated.error_code == 'relationship_not_found'


@pytest.mark.parametrize('operation', ['register', 'end'])
def test_late_rejection_rolls_back_both_owners(operation):
    world = relationship_world()
    if operation == 'end':
        assert execute(world, 'relationship.register', relationship()).ok
    before = {name: deepcopy(system.snapshot()) for name, system in world.systems.items()}
    commits_before = world.kernel.event_store.commits()
    validated = []

    def reject_after_application():
        relation = world.get_system('relationships').relationships['alice-bob']
        edge = world.get_system('networks').edges['relationship:alice-bob']
        assert relation['active'] == edge['active'] == (operation == 'register')
        validated.append(True)
        raise CommandRejected('test_business_rejection', 'reject after both owners applied')

    world.kernel.registry.register_commit_validator('relationship_business_rule', reject_after_application)
    payload = relationship() if operation == 'register' else {'relationship_id': 'alice-bob'}
    result = execute(world, 'relationship.' + operation, payload)
    assert not result.ok
    assert result.error_code == 'test_business_rejection'
    assert validated
    assert {name: system.snapshot() for name, system in world.systems.items()} == before
    assert world.kernel.event_store.commits() == commits_before
    assert not world.kernel.faulted


def test_snapshot_and_commit_tail_restore_relationship_and_route_together():
    world = relationship_world()
    empty_checkpoint = deepcopy(world.snapshot())
    assert execute(world, 'relationship.register', relationship()).ok
    checkpoint = deepcopy(world.snapshot())
    offset = len(world.kernel.event_store.commits())
    assert execute(world, 'relationship.end', {'relationship_id': 'alice-bob'}).ok

    restored = relationship_world()
    restored.restore(checkpoint)
    assert restored.get_system('networks').route('relationships:social', 'alice', 'bob')
    restored.kernel.replay_commits(world.kernel.event_store.commits()[offset:])

    replayed = relationship_world()
    replayed.restore(empty_checkpoint)
    replayed.kernel.replay_commits(world.kernel.event_store.commits())
    for name in ('relationships', 'networks'):
        assert restored.get_system(name).snapshot() == world.get_system(name).snapshot()
        assert replayed.get_system(name).snapshot() == world.get_system(name).snapshot()
    assert replayed.get_system('networks').route('relationships:social', 'alice', 'bob') is None


def test_owner_record_initialization_creates_same_link_as_runtime_registration():
    seeded = register_canonical_systems(World(seed=17))
    apply_owner_records(seeded, {'relationships': [relationship()]},
                        layer_id='organization:contacts@1.5.0', layer_kind='organization_package')
    runtime = relationship_world()
    assert execute(runtime, 'relationship.register', relationship()).ok
    for name in ('relationships', 'networks'):
        assert seeded.get_system(name).snapshot() == runtime.get_system(name).snapshot()
    assert execute(seeded, 'relationship.end', {'relationship_id': 'alice-bob'}).ok
    assert seeded.get_system('networks').route('relationships:social', 'alice', 'bob') is None
