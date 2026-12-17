"""Deferred work survives rest, dependency outages and restart without polling models."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime

import pytest

from lifeworld.actors import (
    ActorRuntime,
    Actor,
    ActorDecision,
    ActorHumanMessage,
    ActorPolicyManifest,
)
from lifeworld.actors.protocol import ActorEventView
from lifeworld.actors.availability import next_available
from lifeworld.core.world import World
from tests.test_actor_protocol import _authority, _permissions


AVAILABILITY = dict(
    timezone="Asia/Shanghai",
    hours={"weekday": [[9, 12], [13, 18]], "weekend": []},
    calendar=None,
)


class CountingPolicy:
    manifest = ActorPolicyManifest(
        "review", "office", ("service_worker",), (), ("work",)
    )
    external_inference = True

    def __init__(self):
        self.calls = []

    def decide(self, observation):
        self.calls.append(
            (
                observation.trigger.event_id,
                observation.trigger.at_sec,
                observation.observed_at_sec,
            )
        )
        return ActorDecision(
            next_state={
                **observation.state,
                "handled": observation.state["handled"] + 1,
            },
            selected_outcome="no_message",
            claimed_effect=observation.actor.authority.claimed_effect_for(
                "no_message", ()
            ),
            domain_intents=(),
            human_message=ActorHumanMessage("", ""),
            wake_at_sec=None,
        )


def build(*, wake=None):
    world = World(epoch=datetime.fromisoformat("2026-09-28T18:30:00+08:00"), seed=35)
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    actor = Actor(
        "reviewer",
        "service_worker",
        "审核员",
        _authority("reviewer"),
        attributes={"availability": deepcopy(AVAILABILITY)},
    )
    policy = CountingPolicy()
    runtime.register_policy(
        package_app_id="office",
        actor=actor,
        policy=policy,
        permissions=_permissions("office", actor.authority),
        initial_state={"active_constraints": [], "handled": 0},
        initial_wake_at_sec=wake,
    )
    return world, runtime, runtime.registry.registrations()[0], policy


def event(world, name):
    return ActorEventView(
        "work", {"request": name}, world.clock.seconds(), world.clock.iso(), name
    )


def drain(runtime):
    for _ in range(20):
        runtime.poll(runtime.ctx.clock.seconds())
        runtime.wait_for_pending_inference()
        runtime.commit_ready()
        if not runtime.has_pending_inference():
            return
    raise AssertionError("Actor queue did not drain")


def test_closed_hours_preserve_distinct_work_and_resume_after_snapshot():
    world, runtime, registration, policy = build()
    for name in ("bank-statement", "hr-proof", "bank-statement"):
        runtime._enqueue_event(registration, event(world, name))
    runtime.poll(0)
    assert not policy.calls and not runtime.has_pending_inference()
    due = 14 * 3600 + 1800
    assert runtime.next_wakeup_sec(0) == due
    world.settle_until(due - 1)
    assert not policy.calls and world.clock.seconds() == due - 1
    saved = world.snapshot()
    other, restored, item, model = build()
    other.restore(saved)
    other.settle_until(due)
    drain(restored)
    assert model.calls == [("bank-statement", 0, due), ("hr-proof", 0, due)]
    assert item.state["handled"] == 2
    assert restored.evidence()["deferred_trigger_count"] == 0
    other.settle_until(due + 7 * 86400)
    assert len(model.calls) == 2


def test_timer_waits_for_shift_without_reading_package_views():
    world, runtime, registration, policy = build(wake=30)
    original = runtime.host.view_provider
    preparations = []

    def prepare(manifest, actor, trigger):
        preparations.append(world.clock.seconds())
        return original(manifest, actor, trigger)

    runtime.host.view_provider = prepare
    world.settle_until(100)
    assert preparations == [] and policy.calls == []
    assert registration.pending_timer_for_sec == 30
    world.settle_until(52200)
    drain(runtime)
    assert preparations == [52200]
    assert registration.pending_timer_for_sec is None


def test_service_fault_keeps_trigger_and_retries_after_explicit_service_recovery():
    from tests.test_actor_package_calls import build as review_world

    world, service, runtime, registration = review_world()
    service.failure = dict(
        incident_id="incident-1",
        instance_id=service.instance_id,
        code="package_execution_failed",
        message="failed",
        traceback="",
        world_time_sec=world.clock.seconds(),
    )
    service.failure_history = [{"incident": deepcopy(service.failure), "recovered_at_sec": None}]
    world.settle_until(100)
    assert not runtime.has_pending_inference()
    assert registration.pending_timer_for_sec == 100
    assert runtime.failure_ledger[-1]["status"] == "ACTOR_DEPENDENCY_UNAVAILABLE"
    assert registration.state["decisions"] == 0
    saved = world.snapshot()
    other, restored_service, restored, item = review_world()
    other.restore(saved)
    other.settle_until(200)
    assert item.state["decisions"] == 0
    restored_service.retry_failed_execution("incident-1")
    other.settle_until(201)
    assert item.state["decisions"] == 1
    assert len(restored_service.state["records"]["reviews"]) == 1
    assert not restored._deferred and other.kernel.status == "RUNNING"


def test_forged_deferred_time_is_rejected_before_installing_state():
    world, runtime, registration, policy = build()
    runtime._enqueue_event(registration, event(world, "request"))
    before = runtime.snapshot()
    invalid = deepcopy(before)
    invalid["deferred"]["review|reviewer"]["resume_at_sec"] = 10
    with pytest.raises(ValueError, match="availability"):
        runtime.restore(invalid)
    assert runtime.snapshot() == before


def test_date_exception_and_overnight_work_windows():
    world, _, registration, _ = build()
    actor = replace(
        registration.actor,
        attributes={
            "availability": {
                "timezone": "Asia/Shanghai",
                "calendar": None,
                "hours": {"default": [[22, 6]], "2026-09-29": []},
            }
        },
    )
    assert next_available(actor, world.clock, 0) == 12600
    # A date closure also removes the previous night's carry.
    at = world.clock.sec_of(datetime.fromisoformat("2026-09-29T01:00:00+08:00"))
    due = world.clock.sec_of(datetime.fromisoformat("2026-09-30T22:00:00+08:00"))
    assert next_available(actor, world.clock, at) == due
