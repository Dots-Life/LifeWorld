from __future__ import annotations

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelQuery,
)
from lifeworld.core.base_system import BaseSystem
from lifeworld.core.causality import (
    CAUSAL_GRAPH_SCHEMA_ID,
    CausalGraph,
)
from lifeworld.core.event_contracts import AudienceContract, CAUSAL_ROLE_INTERNAL
from lifeworld.core.events import (
    CATEGORY_SYSTEM,
    CATEGORY_WORLD,
    Event,
    SystemEvents,
    WorldEvents,
)
from lifeworld.core.world import World
from lifeworld.domain import (
    CommitmentSystem,
    CommunicationSystem,
    InstitutionSystem,
    NetworkSystem,
    ResourceSystem,
)
from lifeworld.kernel import (
    CommandEnvelope,
    CommandPlan,
    CommandRejected,
    EffectRequest,
    ScheduleRequest,
    WorldFaultedError,
)
from lifeworld.simulation.regional_impacts import (
    REGIONAL_IMPACT_PROCESS_REF,
    REGIONAL_IMPACT_SOURCE_REF,
    register_regional_impact_source,
)
from lifeworld.actors import (
    Actor,
    ActorAuthority,
    ActorDecision,
    ActorHumanMessage,
    ActorPolicyManifest,
    ActorProjectionScope,
    ActorRuntime,
)

DAY = 86400


def execute(world, kind, payload, *, actor="user", source="system:test", ref=""):
    return world.kernel.execute_batch(
        (
            CommandEnvelope(
                kind, payload, actor_ref=actor, source=source, aggregate_ref=ref
            ),
        )
    )


def resource_world():
    world = World(seed=19)
    resources = world.register_system(ResourceSystem(world.ctx))
    resources.define("wallet", "bank", "budget", "cent")
    resources.open_account("wallet", "user", 100)
    resources.open_account("wallet", "merchant", 0)
    return world, resources


def test_overlapping_batch_authority_is_rejected_before_mutation():
    world, resources = resource_world()
    before_events = world.kernel.event_store.events()
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "resource.hold",
                {
                    "resource_id": "wallet",
                    "holder_ref": "user",
                    "hold_id": "h1",
                    "amount": 60,
                },
                actor_ref="user",
                aggregate_ref="resource-account:wallet|user",
            ),
            CommandEnvelope(
                "resource.hold",
                {
                    "resource_id": "wallet",
                    "holder_ref": "user",
                    "hold_id": "h2",
                    "amount": 60,
                },
                actor_ref="user",
                aggregate_ref="resource-account:wallet|user",
            ),
        )
    )
    assert not result.ok
    assert result.error_code == "batch_authority_conflict"
    assert resources.available("wallet", "user") == 100
    assert resources.holds == {}
    assert world.kernel.event_store.events() == before_events
    assert world.kernel.unit_of_work.revisions == {}

    assert world.kernel.status == "RUNNING"
    assert world.kernel.incidents.records() == ()


class FailingReducer(BaseSystem):
    name = "failing_reducer"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.value = 0

    def register(self):
        self.ctx.bus.contracts.register_internal(
            "FailAfterMutation",
            required=(),
            properties={"metadata": ("object",)},
            categories=("system",),
            producer_systems=(self.name,),
            consumer_systems=(self.name,),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
        self.ctx.bus.subscribe(
            "FailAfterMutation", self.on_event, subscriber_name=self.name
        )
        self.ctx.kernel.registry.register_command(
            "failure.trigger",
            lambda command: CommandPlan(
                events=(Event("FailAfterMutation", {}),), changed_refs=("failure:1",)
            ),
            producer_system=self.name,
        )

    def on_event(self, event):
        self.value += 1
        raise RuntimeError("injected reducer failure")

    def snapshot(self):
        return {"value": self.value}

    def restore(self, state):
        self.value = int(state.get("value", 0))


def test_reducer_failure_faults_world_and_preserves_incident_evidence():
    world = World(seed=2)
    reducer = world.register_system(FailingReducer(world.ctx))
    result = execute(world, "failure.trigger", {}, ref="failure:1")
    assert not result.ok
    assert result.error_code == "service_unavailable"
    assert result.result["reference"].startswith("incident-")
    assert (
        reducer.value == 0
    )  # Unpublished state is restored; diagnostics retain the attempt.
    assert [event.type for event in world.bus.log] == ["FailAfterMutation"]
    assert world.kernel.event_store.events() == ()
    assert world.kernel.scheduler.pending() == ()
    assert world.kernel.status == "FAULTED"

    incident = world.kernel.incidents.latest
    assert incident is not None
    assert incident["code"] == "commit_pipeline_exception"
    assert incident["phase"] == "event_application"
    assert incident["commands"][0]["kind"] == "failure.trigger"
    assert incident["staged_events"][0]["type"] == "FailAfterMutation"
    assert "injected reducer failure" in incident["traceback"]

    refused = execute(world, "failure.trigger", {}, ref="failure:1")
    assert refused.error_code == "service_unavailable"
    with pytest.raises(WorldFaultedError):
        world.snapshot()


def test_business_rejection_does_not_fault_world():
    world, resources = resource_world()
    result = execute(
        world,
        "resource.hold",
        {
            "resource_id": "wallet",
            "holder_ref": "user",
            "hold_id": "too-large",
            "amount": 101,
        },
        ref="resource-account:wallet|user",
    )
    assert not result.ok
    assert result.error_code == "resource_insufficient"
    assert resources.available("wallet", "user") == 100
    assert world.kernel.status == "RUNNING"
    assert world.kernel.incidents.records() == ()


class InvariantBreakingReducer(BaseSystem):
    name = "invariant_breaker"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.value = 0

    def register(self):
        self.ctx.bus.contracts.register_internal(
            "InvariantBroken",
            required=(),
            properties={"metadata": ("object",)},
            categories=("system",),
            producer_systems=(self.name,),
            consumer_systems=(self.name,),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
        self.ctx.bus.subscribe(
            "InvariantBroken",
            self._on_event,
            subscriber_name=self.name,
        )
        self.ctx.kernel.registry.register_command(
            "invariant.break",
            lambda command: CommandPlan(
                events=(Event("InvariantBroken", {}),),
                changed_refs=("invariant:1",),
            ),
            producer_system=self.name,
        )
        self.ctx.kernel.registry.register_invariant(
            "invariant_breaker.non_negative",
            self._check_non_negative,
        )

    def _on_event(self, event):
        self.value = -1

    def _check_non_negative(self):
        if self.value < 0:
            raise ValueError("value cannot be negative")

    def snapshot(self):
        return {"value": self.value}

    def restore(self, state):
        self.value = int(state.get("value", 0))


def test_post_reducer_invariant_violation_faults_world():
    world = World(seed=20)
    reducer = world.register_system(InvariantBreakingReducer(world.ctx))
    result = execute(world, "invariant.break", {}, ref="invariant:1")

    assert result.error_code == "service_unavailable"
    assert reducer.value == 0
    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "invariant_violation"
    assert world.kernel.incidents.latest["phase"] == "invariant_check"
    assert world.kernel.event_store.events() == ()


def test_unexpected_planner_exception_faults_without_world_mutation():
    world = World(seed=21)

    def crash_planner(command):
        del command
        raise RuntimeError("injected planner defect")

    world.kernel.registry.register_command("planner.crash", crash_planner)
    result = execute(world, "planner.crash", {})

    assert result.error_code == "service_unavailable"
    assert world.kernel.status == "FAULTED"
    assert world.kernel.event_store.events() == ()
    assert world.bus.log == []
    assert world.kernel.incidents.latest["code"] == "planner_exception"
    assert world.kernel.incidents.latest["phase"] == "planning"


def test_non_contiguous_replay_tail_faults_fresh_world():
    world = World(seed=22)
    gap_commit = {
        "commit_id": "gap-commit",
        "commit_seq": 1,
        "events": [],
        "schedules": [],
        "effects": [],
        "revision_updates": {},
        "receipt": None,
        "consumed_schedule_ids": [],
        "world_sec": 0,
    }
    with pytest.raises(WorldFaultedError):
        world.kernel.replay_commits([gap_commit])

    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "journal_tail_gap"


def test_malformed_replay_envelope_faults_before_world_mutation():
    world = World(seed=220)
    before = deepcopy(world.snapshot())

    with pytest.raises(WorldFaultedError):
        world.kernel.replay_commits([{"commit_seq": 0}])

    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "journal_tail_contract_violation"
    assert world.kernel.event_store.snapshot() == before["kernel"]["event_store"]
    assert world.kernel.unit_of_work.snapshot() == before["kernel"]["unit_of_work"]


def test_snapshot_plus_commit_tail_rebuilds_exact_resource_state():
    world, resources = resource_world()

    snapshot = deepcopy(world.snapshot())
    offset = world.kernel.event_store.position
    result = execute(
        world,
        "resource.transfer",
        {
            "resource_id": "wallet",
            "from_ref": "user",
            "to_ref": "merchant",
            "amount": 35,
        },
        actor="user",
        source="app:bank",
        ref="resource-account:wallet|user",
    )
    assert result.ok
    tail = world.kernel.event_store.tail(offset)

    restored, restored_resources = resource_world()
    replay_domain_tail(restored, snapshot, tail)
    assert restored_resources.snapshot() == resources.snapshot()
    assert (
        restored.kernel.unit_of_work.snapshot() == world.kernel.unit_of_work.snapshot()
    )
    assert restored.kernel.event_store.position == world.kernel.event_store.position


def test_outbox_handler_failure_faults_world_without_retrying():
    world = World(seed=23)

    def fail_delivery(message):
        del message
        raise ConnectionError("destination temporarily unavailable")

    world.kernel.outbox.register_handler("mail-gateway", fail_delivery)
    world.kernel.registry.register_command(
        "test.send_effect",
        lambda command: CommandPlan(
            {"queued": True},
            effects=(
                EffectRequest(
                    kind="notification",
                    payload={"text": "hello"},
                    destination="mail-gateway",
                    dedupe_key="mail:hello",
                    not_before_sec=0,
                    effect_id="effect-1",
                ),
            ),
        ),
    )

    assert execute(world, "test.send_effect", {}).ok
    with pytest.raises(WorldFaultedError):
        world.kernel.deliver_due(0)

    message = world.kernel.outbox.snapshot()["messages"][0]
    assert message["status"] == "pending"
    assert "attempts" not in message
    assert "last_error" not in message
    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "delivery_pipeline_exception"


class CrashingActorRuntime:
    def next_wakeup_sec(self, now_sec):
        del now_sec
        return None

    def poll(self, now_sec):
        del now_sec
        raise RuntimeError("injected actor policy failure")

    def snapshot(self):
        return {}


def test_actor_runtime_exception_faults_world_settlement():
    world = World(seed=24)
    world.attach_actor_runtime(CrashingActorRuntime())

    with pytest.raises(WorldFaultedError):
        world.sync()

    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "settlement_exception"
    assert world.kernel.incidents.latest["phase"] == "settlement"
    assert "injected actor policy failure" in world.kernel.incidents.latest["traceback"]


def test_long_jump_preserves_each_scheduled_event_time():
    world = World(seed=3)
    for event_type in ("DayOne", "DayTwo"):
        world.bus.contracts.register_internal(
            event_type,
            required=(),
            properties={"metadata": ("object",)},
            categories=("system",),
            producer_systems=("kernel",),
            consumer_systems=(),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            DAY,
            CommandEnvelope(
                "kernel.publish_event", {"event_type": "DayOne", "payload": {}}
            ),
            "test",
        )
    )
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            2 * DAY,
            CommandEnvelope(
                "kernel.publish_event", {"event_type": "DayTwo", "payload": {}}
            ),
            "test",
        )
    )
    world.clock.skip(3 * DAY)
    world.sync()
    events = [event for event in world.bus.log if event.type in {"DayOne", "DayTwo"}]
    assert [(event.type, event.at_sec) for event in events] == [
        ("DayOne", DAY),
        ("DayTwo", 2 * DAY),
    ]


def test_authoritative_query_cache_invalidates_after_kernel_commit():
    world = World(seed=3)
    world.register_system(CommunicationSystem(world.ctx))
    mailbox_request = KernelQuery(
        "communications",
        "user",
        "communication.inbox.read",
        {"unread_only": False, "include_sent": True},
        resource_ref="communication-mailbox:user",
    )
    mailbox_grant = KernelCapabilityGrant("communication.inbox.read")
    assert world.kernel.query(mailbox_request, mailbox_grant).result["messages"] == []

    payload = {
        "message_id": "cache-message",
        "recipient_ref": "support:care",
        "body": "please confirm",
        "thread_id": "thread-cache",
        "delivery_delay_sec": 2,
    }
    assert execute(
        world,
        "communication.message.send",
        payload,
        actor="user",
        ref="message:cache-message",
    ).ok
    mailbox = world.kernel.query(mailbox_request, mailbox_grant).result["messages"]
    assert len(mailbox) == 1
    assert mailbox[0]["status"] == "queued"

    request = KernelQuery(
        "communications",
        "user",
        "communication.thread.read",
        {"thread_id": "thread-cache"},
        resource_ref="thread:thread-cache",
    )
    grant = KernelCapabilityGrant("communication.thread.read")
    queued = world.kernel.query(request, grant).result["messages"]
    assert len(queued) == 1
    assert queued[0]["status"] == "queued"

    recipient_request = KernelQuery(
        "communications",
        "support:care",
        "communication.thread.read",
        {"thread_id": "thread-cache"},
        resource_ref="thread:thread-cache",
    )
    assert world.kernel.query(recipient_request, grant).result["messages"] == []
    assert len(world.kernel.projections.snapshot()["cache"]) == 3

    world.clock.skip_to(2)
    world.sync()

    messages = world.kernel.query(request, grant).result["messages"]
    assert len(messages) == 1
    assert messages[0]["status"] == "delivered"
    mailbox = world.kernel.query(mailbox_request, mailbox_grant).result["messages"]
    assert len(mailbox) == 1
    assert mailbox[0]["status"] == "delivered"
    assert world.kernel.projections.inbox("communications") == []
    assert len(world.kernel.projections.snapshot()["cache"]) == 3


def test_projection_delay_and_app_owned_cache():
    world = World(seed=4)
    truth = {"condition": "rain"}
    grant = KernelCapabilityGrant(
        "weather.read",
        constraints={
            "observation": {
                "source_id": "weather-station",
                "refresh_delay_sec": 60,
                "ttl_sec": 300,
            }
        },
    )

    def read():
        return world.kernel.projections.query(
            consumer_id="weather-app",
            actor_id="user",
            capability="weather.read",
            payload={},
            resource_ref="weather:city",
            constraints=grant.constraints,
            loader=lambda: deepcopy(truth),
            truth_revision=world.kernel.event_store.position + world.clock.seconds(),
        )

    first = read()
    assert first["pending"]
    pending_state = world.kernel.projections.snapshot()
    assert pending_state["pending"][0]["sink"] == "query_cache"
    world.kernel.projections.restore(pending_state)

    world.bus.contracts.register_internal(
        "WeatherTruthChanged",
        required=(),
        properties={"metadata": ("object",)},
        categories=("system",),
        producer_systems=("test",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    truth["condition"] = "sunny"
    world.kernel.event_port.publish(
        Event(
            "WeatherTruthChanged",
            {},
            source="system:test",
            aggregate_ref="weather:city",
        )
    )
    replacement = read()
    assert replacement["pending"]
    pending_state = world.kernel.projections.snapshot()
    assert len(pending_state["pending"]) == 1
    assert pending_state["pending"][0]["record"]["payload"] == {"condition": "sunny"}

    world.clock.skip(60)
    world.sync()
    second = read()
    assert second == {"condition": "sunny"}
    assert "_observation" not in second


def test_commitment_breaches_at_its_real_deadline():
    world = World(seed=5)
    commitments = world.register_system(CommitmentSystem(world.ctx))
    result = execute(
        world,
        "commitment.create",
        {
            "commitment_id": "lease-1",
            "activate": False,
            "participants": ["user", "landlord"],
            "obligations": [
                {
                    "obligation_id": "pay-rent",
                    "obligor_ref": "user",
                    "obligee_ref": "landlord",
                    "due_sec": DAY,
                    "remedies": ["late_fee"],
                }
            ],
        },
        actor="user",
        ref="commitment:lease-1",
    )
    assert result.ok
    assert execute(
        world, "commitment.accept", {"commitment_id": "lease-1"}, actor="landlord"
    ).ok
    assert execute(
        world, "commitment.activate", {"commitment_id": "lease-1"}, actor="user"
    ).ok
    world.clock.skip(2 * DAY)
    world.sync()
    value = commitments.commitments["lease-1"]
    assert value["status"] == "breached"
    breach = next(
        event for event in world.bus.log if event.type == "CommitmentBreached"
    )
    assert breach.at_sec == DAY


def test_institution_queue_respects_capacity_and_completes():
    world = World(seed=6)
    institutions = world.register_system(InstitutionSystem(world.ctx))
    institutions.add(
        "clinic",
        "社区门诊",
        "medical",
        services={"consult": {"capacity": 1, "duration_sec": 30, "sla_sec": 600}},
    )
    for request_id, actor in (("r1", "u1"), ("r2", "u2")):
        assert execute(
            world,
            "institution.request.submit",
            {
                "request_id": request_id,
                "institution_id": "clinic",
                "service_id": "consult",
            },
            actor=actor,
            ref=f"institution-request:{request_id}",
        ).ok
    world.clock.skip(120)
    world.sync()
    assert institutions.requests["r1"]["status"] == "completed"
    assert institutions.requests["r2"]["status"] == "completed"
    starts = [
        event for event in world.bus.log if event.type == "InstitutionRequestStarted"
    ]
    assert starts[1].at_sec >= starts[0].at_sec + 30


def test_typed_network_propagates_with_route_delay():
    world = World(seed=7)
    networks = world.register_system(NetworkSystem(world.ctx))
    networks.define_layer("social", "social", propagation_speed=2)
    for node in ("a", "b", "c"):
        networks.add_node(node, "person")
    networks.connect("ab", "social", "a", "b", distance=4, reliability=0.9)
    networks.connect("bc", "social", "b", "c", distance=6, reliability=0.8)
    result = execute(
        world,
        "network.signal.propagate",
        {
            "signal_id": "notice",
            "layer_id": "social",
            "origin_ref": "a",
            "target_refs": ["c"],
            "topic": "notice",
            "payload": {"text": "hello"},
        },
        actor="a",
        ref="network-signal:notice:c",
    )
    assert result.ok
    world.clock.skip(4)
    world.sync()
    assert networks.deliveries == {}
    world.clock.skip(1)
    world.sync()
    delivery = networks.deliveries["notice|c"]
    assert delivery["delivered_at_sec"] == 5
    assert delivery["confidence"] == 0.72


def test_institution_service_is_a_fulfilled_commitment():
    world = World(seed=8)
    commitments = world.register_system(CommitmentSystem(world.ctx))
    institutions = world.register_system(InstitutionSystem(world.ctx))
    institutions.add(
        "visa-center",
        "签证受理中心",
        "government",
        services={"review": {"capacity": 1, "duration_sec": 30, "sla_sec": 300}},
    )
    result = execute(
        world,
        "institution.request.submit",
        {
            "request_id": "visa-1",
            "institution_id": "visa-center",
            "service_id": "review",
        },
        actor="user",
        ref="institution-request:visa-1",
    )
    assert result.ok
    linked = commitments.commitments["institution-request:visa-1"]
    assert linked["status"] == "active"
    assert linked["obligations"][0]["due_sec"] == 300

    world.clock.skip(60)
    world.sync()

    assert institutions.requests["visa-1"]["status"] == "completed"
    assert linked["status"] == "fulfilled"
    assert linked["obligations"][0]["status"] == "satisfied"


class WeatherObserverPolicy:
    manifest = ActorPolicyManifest(
        policy_id="weather-observer",
        owner_app_id="weather",
        actor_kinds=("resident",),
        subscriptions=("WeatherChanged",),
    )

    def decide(self, observation):
        assert "world" not in observation.views
        assert observation.trigger.payload == {"area": "downtown", "condition": "rain"}
        next_state = deepcopy(observation.state)
        next_state["condition"] = observation.trigger.payload["condition"]
        return ActorDecision(
            next_state=next_state,
            selected_outcome="no_message",
            claimed_effect=(
                observation.actor.authority.claimed_effect_for("no_message", ())
            ),
            domain_intents=(),
            human_message=ActorHumanMessage("", ""),
        )


def test_actor_policy_reacts_only_through_directional_projection():
    world = World(seed=9)
    simulator = world.attach_actor_runtime(ActorRuntime(world.ctx))
    actor_id = "resident-1"
    authority = ActorAuthority.from_dict(
        {
            "subject_scope": [actor_id],
            "capabilities": [],
            "fulfillment_policy": {
                "mode": "keeps_promises",
                "reachable_outcomes": [
                    {
                        "outcome_id": "no_message",
                        "claim": {
                            "effect_type": "none",
                            "subject_scope": [actor_id],
                            "resource_pattern": "",
                            "allowed_fulfillments": ["none"],
                            "backing_intent_capability": None,
                        },
                        "domain_intents": [],
                    }
                ],
            },
        },
        actor_id=actor_id,
    )
    simulator.register_policy(
        package_app_id="weather",
        actor=Actor(
            actor_id,
            "resident",
            "Resident",
            authority,
            projection=ActorProjectionScope(area_refs=("downtown",)),
        ),
        policy=WeatherObserverPolicy(),
        permissions=AppPermissionProfile(app_id="weather"),
        initial_state={"active_constraints": []},
        source_id="weather-broadcast",
    )

    world.publish_external_event(
        Event(
            "WeatherChanged",
            {"area": "downtown", "condition": "rain"},
            source="system:environment",
            category="world",
        )
    )
    world.sync()

    registration = simulator.registry.get("weather-observer", actor_id)
    assert registration.state == {
        "active_constraints": [],
        "condition": "rain",
    }
    assert not [event for event in world.bus.log if event.source.startswith("actor:")]
    beliefs = world.kernel.projections.beliefs(actor_id)
    assert beliefs[0]["condition"] == "rain"


class CascadingReducer(BaseSystem):
    name = "cascading_reducer"

    def register(self):
        self.ctx.bus.contracts.register_internal(
            "RootFact",
            required=("value",),
            properties={"value": ("number",)},
            categories=("system",),
            producer_systems=("app:test",),
            consumer_systems=(self.name,),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
        self.ctx.bus.contracts.register_internal(
            "DerivedFact",
            required=("root_event_id",),
            properties={"root_event_id": ("string",)},
            categories=("system",),
            producer_systems=(self.name,),
            consumer_systems=(),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
        self.ctx.bus.subscribe(
            "RootFact",
            self._on_root,
            subscriber_name=self.name,
        )

    def _on_root(self, event):
        self._publish(
            Event(
                "DerivedFact",
                {"root_event_id": event.event_id},
                source="system:cascade",
            )
        )

    def snapshot(self):
        return {}

    def restore(self, state):
        del state


def test_root_and_reducer_cascade_share_one_atomic_commit():
    world = World(seed=10)
    world.register_system(CascadingReducer(world.ctx))

    world.kernel.event_port.publish(Event("RootFact", {"value": 1}, source="app:test"))

    commits = world.kernel.event_store.commits()
    assert len(commits) == 1
    assert [row["type"] for row in commits[0]["events"]] == [
        "RootFact",
        "DerivedFact",
    ]
    assert {row["commit_id"] for row in commits[0]["events"]} == {
        commits[0]["commit_id"]
    }


def test_idempotency_receipt_is_checked_inside_single_writer_lock():
    world, resources = resource_world()
    barrier = Barrier(2)
    commands = (
        CommandEnvelope(
            "resource.transfer",
            {
                "resource_id": "wallet",
                "from_ref": "user",
                "to_ref": "merchant",
                "amount": 10,
            },
            actor_ref="user",
            aggregate_ref="resource-account:wallet|user",
        ),
    )

    def submit():
        barrier.wait()
        return world.kernel.execute_batch(
            commands,
            request_id="same-logical-request",
            receipt_key="app:test:same-key",
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: submit(), range(2)))

    assert all(result.ok for result in results)
    assert resources.available("wallet", "user") == 90
    assert resources.available("wallet", "merchant") == 10
    assert len(world.kernel.event_store.commits()) == 1


def test_schedule_due_at_current_moment_is_settled():
    world = World(seed=11)
    world.bus.contracts.register_internal(
        "DueNow",
        required=("value",),
        properties={"value": ("number",)},
        categories=("system",),
        producer_systems=("kernel",),
        consumer_systems=(),
        causal_role=CAUSAL_ROLE_INTERNAL,
        projectable=False,
        audience=AudienceContract(),
        allow_extra=False,
    )
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            0,
            CommandEnvelope(
                "kernel.publish_event",
                {"event_type": "DueNow", "payload": {"value": 1}},
            ),
            "test",
        )
    )

    world.sync()

    assert [event.type for event in world.bus.log] == ["DueNow"]
    assert world.kernel.scheduler.pending() == ()


def _reject_expected_scheduled_command(command):
    del command
    raise CommandRejected("resource_unavailable", "state changed before execution")


def test_business_rejected_schedule_is_dead_lettered_and_not_revived_by_replay():
    world = World(seed=12)
    world.kernel.registry.register_command(
        "test.expected_rejection",
        _reject_expected_scheduled_command,
    )
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            10,
            CommandEnvelope("test.expected_rejection", {}),
            "test",
        )
    )
    snapshot = deepcopy(world.snapshot())
    offset = world.kernel.event_store.position

    world.clock.skip_to(10)
    world.sync()
    tail = world.kernel.event_store.tail(offset)

    assert world.kernel.scheduler.pending() == ()
    assert any(event.type == "ScheduledCommandRejected" for event in world.bus.log)
    assert world.kernel.status == "RUNNING"

    restored = World(seed=12)
    restored.kernel.registry.register_command(
        "test.expected_rejection",
        _reject_expected_scheduled_command,
    )
    replay_domain_tail(restored, snapshot, tail)
    assert restored.kernel.scheduler.pending() == ()
    assert restored.clock.seconds() == 10
    assert any(event.type == "ScheduledCommandRejected" for event in restored.bus.log)


def test_unknown_engine_owned_scheduled_command_faults_world():
    world = World(seed=120)
    world.kernel.scheduler.schedule(
        ScheduleRequest(
            10,
            CommandEnvelope("command.does.not.exist", {}),
            "test",
        )
    )
    world.clock.skip_to(10)

    with pytest.raises(WorldFaultedError):
        world.sync()

    assert world.kernel.status == "FAULTED"
    assert (
        world.kernel.incidents.latest["code"] == "scheduled_command_contract_violation"
    )


def test_eventless_commit_replays_its_world_time():
    world = World(seed=13)
    world.kernel.registry.register_command(
        "test.noop",
        lambda command: CommandPlan({"ok": True}),
    )
    snapshot = deepcopy(world.snapshot())
    offset = world.kernel.event_store.position
    world.clock.skip_to(100)
    assert execute(world, "test.noop", {}).ok

    restored = World(seed=13)
    restored.kernel.registry.register_command(
        "test.noop",
        lambda command: CommandPlan({"ok": True}),
    )
    replay_domain_tail(restored, snapshot, world.kernel.event_store.tail(offset))
    assert restored.clock.seconds() == 100


def test_projection_cache_is_partitioned_by_observation_policy():
    world = World(seed=14)

    def read(constraints):
        return world.kernel.projections.query(
            consumer_id="records",
            actor_id="user",
            capability="private.record.read",
            payload={},
            resource_ref="record:one",
            constraints=constraints,
            loader=lambda: {"public": "visible", "secret": "restricted"},
            truth_revision=0,
        )

    assert read({}) == {"public": "visible", "secret": "restricted"}
    assert read({"observation": {"allowed_fields": ["public"]}}) == {
        "public": "visible"
    }


def _kernel_causal_world() -> tuple[World, CausalGraph]:
    world = World(seed=131)
    graph_ref = "causal-graph:kernel-ledger-test"
    node_ref = "causal-node:kernel-ledger-test:observation"
    correlation_ref = "causal-correlation:kernel-ledger-test"
    source_ref = "source:kernel-ledger-weather"
    envelope = {
        "causal_graph_ref": graph_ref,
        "causal_node_ref": node_ref,
        "root_causal_node_refs": [node_ref],
        "parent_causal_node_refs": [node_ref],
        "causal_correlation_refs": [correlation_ref],
        "source_ref": source_ref,
    }
    graph = CausalGraph.from_mapping(
        {
            "schema_id": CAUSAL_GRAPH_SCHEMA_ID,
            "graph_ref": graph_ref,
            "starts_at": "2026-01-01T00:00:00+08:00",
            "horizon_sec": 300,
            "sources": [
                {
                    "source_ref": source_ref,
                    "kind": "world_data",
                    "producer_system": "external-driver",
                }
            ],
            "nodes": [
                {
                    **envelope,
                    "event_type": WorldEvents.HAZARD_OBSERVATION_RECORDED,
                    "payload": {
                        "area": "area:kernel-ledger-test",
                        "hazard_ref": "hazard:kernel-ledger-test",
                        "observation_ref": "observation:kernel-ledger-test",
                        "hazard_kind": "storm",
                        "observed_at": "2026-01-01T00:00:00+08:00",
                        "wind_speed_mps": 21.0,
                        "rainfall_mm_per_hour": 18.0,
                    },
                    "delay": {"minimum_sec": 0, "maximum_sec": 0},
                }
            ],
        },
        event_contracts=world.event_contracts,
    )
    world.kernel.external_driver_plans.register(graph)
    register_regional_impact_source(world.kernel.derived_causal_sources)
    return world, graph


def _authored_hazard_event(
    graph: CausalGraph,
    **payload_updates,
) -> Event:
    node = graph.nodes[0]
    return Event(
        WorldEvents.HAZARD_OBSERVATION_RECORDED,
        {
            **node.payload,
            **node.envelope.as_dict(),
            **payload_updates,
        },
        "system:external-driver",
        CATEGORY_WORLD,
    )


def _kernel_publish_command(event: Event) -> CommandEnvelope:
    return CommandEnvelope(
        "kernel.publish_event",
        {
            "event_type": event.type,
            "payload": deepcopy(event.payload),
            "source": event.source,
            "category": event.category,
        },
        source=event.source,
    )


def _forged_regional_event(graph: CausalGraph) -> Event:
    root = graph.nodes[0].envelope
    missing_parent = "causal-node:kernel-ledger-test:missing"
    derivation = {
        "producer_process_ref": REGIONAL_IMPACT_PROCESS_REF,
        "tick": 0,
        "input_refs": [
            "observation:kernel-ledger-test",
            "regional-impact-profile:kernel-ledger-test",
        ],
        "event_type": SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        "output_discriminator": "mobility_capacity",
    }
    return Event(
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        {
            "area": "area:kernel-ledger-test",
            "capacity_ratio": 0.5,
            "unit": "ratio",
            "profile_ref": "regional-impact-profile:kernel-ledger-test",
            "driver_observation_refs": ["observation:kernel-ledger-test"],
            "inputs": {},
            "causal_derivation": derivation,
            "causal_graph_ref": graph.graph_ref,
            "causal_node_ref": "causal-node:kernel-ledger-test:realized:forged",
            "root_causal_node_refs": [root.causal_node_ref],
            "parent_causal_node_refs": [missing_parent],
            "causal_correlation_refs": list(root.causal_correlation_refs),
            "source_ref": REGIONAL_IMPACT_SOURCE_REF,
        },
        "system:regional-impact",
        CATEGORY_SYSTEM,
    )


def test_kernel_causal_batch_faults_without_publishing_partial_sequence():
    class ReducerProbe(BaseSystem):
        name = "causal_reducer_probe"

        def __init__(self, ctx):
            super().__init__(ctx)
            self.observation_count = 0

        def register(self) -> None:
            self.ctx.bus.subscribe(
                WorldEvents.HAZARD_OBSERVATION_RECORDED,
                self._on_observation,
                subscriber_name=self.name,
            )

        def _on_observation(self, _event: Event) -> None:
            self.observation_count += 1

        def snapshot(self) -> dict[str, int]:
            return {"observation_count": self.observation_count}

        def restore(self, state: dict[str, int]) -> None:
            self.observation_count = int(state["observation_count"])

    world, graph = _kernel_causal_world()
    reducer = world.register_system(ReducerProbe(world.ctx))
    result = world.kernel.execute_batch(
        (
            _kernel_publish_command(_authored_hazard_event(graph)),
            _kernel_publish_command(_forged_regional_event(graph)),
        ),
        request_id="causal-batch-invalid-second",
    )

    assert not result.ok
    assert result.error_code == "service_unavailable"
    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "causal_invariant_violation"
    assert reducer.observation_count == 0
    assert world.kernel.event_store.events() == ()
    assert world.kernel.event_store.commits() == ()
    assert world.kernel.realized_causal_ledger.records() == ()


def test_kernel_causal_ledger_rejects_authored_payload_forgery_atomically():
    world, graph = _kernel_causal_world()

    with pytest.raises(WorldFaultedError):
        world.publish_external_event(_authored_hazard_event(graph, wind_speed_mps=99.0))

    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "causal_invariant_violation"
    assert world.kernel.event_store.events() == ()
    assert world.kernel.realized_causal_ledger.records() == ()


def test_kernel_causal_ledger_rejects_unknown_derived_parent_atomically():
    world, graph = _kernel_causal_world()
    node = graph.nodes[0]
    missing_parent = "causal-node:kernel-ledger-test:missing"
    derivation = {
        "producer_process_ref": REGIONAL_IMPACT_PROCESS_REF,
        "tick": 0,
        "input_refs": [
            "observation:kernel-ledger-test",
            "regional-impact-profile:kernel-ledger-test",
        ],
        "event_type": SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
        "output_discriminator": "mobility_capacity",
    }

    with pytest.raises(WorldFaultedError):
        world.publish_external_event(
            Event(
                SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,
                {
                    "area": "area:kernel-ledger-test",
                    "capacity_ratio": 0.5,
                    "unit": "ratio",
                    "profile_ref": "regional-impact-profile:kernel-ledger-test",
                    "driver_observation_refs": ["observation:kernel-ledger-test"],
                    "inputs": {},
                    "causal_derivation": derivation,
                    "causal_graph_ref": graph.graph_ref,
                    "causal_node_ref": (
                        "causal-node:kernel-ledger-test:realized:forged"
                    ),
                    "root_causal_node_refs": [node.envelope.causal_node_ref],
                    "parent_causal_node_refs": [missing_parent],
                    "causal_correlation_refs": list(
                        node.envelope.causal_correlation_refs
                    ),
                    "source_ref": REGIONAL_IMPACT_SOURCE_REF,
                },
                "system:regional-impact",
                CATEGORY_SYSTEM,
            )
        )

    assert world.kernel.status == "FAULTED"
    assert world.kernel.incidents.latest["code"] == "causal_invariant_violation"
    assert world.kernel.event_store.events() == ()
    assert world.kernel.realized_causal_ledger.records() == ()


def test_kernel_causal_ledger_restores_from_authoritative_event_store():
    world, graph = _kernel_causal_world()
    committed = world.publish_external_event(_authored_hazard_event(graph))
    assert committed.event_id
    snapshot = deepcopy(world.snapshot())

    restored, _ = _kernel_causal_world()
    restored.restore(snapshot)

    assert (
        restored.kernel.realized_causal_ledger.digest()
        == world.kernel.realized_causal_ledger.digest()
    )
    assert (
        restored.kernel.realized_causal_ledger.records()
        == world.kernel.realized_causal_ledger.records()
    )


def test_kernel_causal_ledger_rejects_forged_replay_before_journal_commit():
    source, graph = _kernel_causal_world()
    source.publish_external_event(_authored_hazard_event(graph))
    forged_tail = list(deepcopy(source.kernel.event_store.commits()))
    forged_tail[0]["events"][0]["payload"]["wind_speed_mps"] = 99.0

    target, _ = _kernel_causal_world()
    with pytest.raises(WorldFaultedError):
        target.kernel.replay_commits(forged_tail)

    assert target.kernel.status == "FAULTED"
    assert target.kernel.incidents.latest["code"] == "causal_invariant_violation"
    assert target.kernel.event_store.events() == ()
    assert target.kernel.realized_causal_ledger.records() == ()
