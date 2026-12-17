"""Elapsed effort, bounded latent dynamics, measurements and official release."""

from tests.kernel_replay import replay_domain_tail

from tests.failstop_assertions import assert_failed_world

from copy import deepcopy
import math

import pytest

from lifeworld.authoring.contracts import capability
from lifeworld.core.world import World
from lifeworld.domain.authority import AuthoritySystem
from lifeworld.domain.development import DevelopmentSystem
from lifeworld.domain.identity import IdentitySystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.kernel import CommandEnvelope, CommandRejected


def build():
    world = World(seed=36)
    for kind in (IdentitySystem, AuthoritySystem, ResourceSystem, DevelopmentSystem):
        world.register_system(kind(world.ctx))
    world.get_system("identity").add_subject("resident", "学员")
    return world


def envelope(operation, actor="resident", **payload):
    return CommandEnvelope(operation, payload, actor_ref=actor, source="app:learning")


def call(world, operation, actor="resident", **payload):
    return world.kernel.execute_batch((envelope(operation, actor, **payload),))


def query(world, name, actor="resident", **payload):
    spec = capability(name)
    spec.validate_input(payload)
    result = world.kernel.registry.query(name, payload, actor, "", {})
    spec.validate_output(result)
    return result


def model(world, **overrides):
    row = dict(
        model_id="skills",
        owner_ref="school",
        name="练习熟练度",
        unit="score",
        minimum=0,
        maximum=100,
        baseline=10,
        decay_per_day=0,
        measurement_error=0,
        measurement_bias=0,
        self_measurement=True,
        pass_threshold=50,
        higher_is_better=True,
        evidence_valid_sec=86400,
        activities=[
            dict(
                kind="practice",
                gain_per_hour=10,
                variability=0,
                min_duration_sec=60,
                max_duration_sec=86400,
            )
        ],
    )
    row.update(overrides)
    result = call(world, "development.model.define", actor="school", **row)
    assert result.ok, result
    assert call(world, "development.profile.enroll", model_id=row["model_id"]).ok
    return row


def start(world, ref="practice", duration=3600, models=None):
    result = call(
        world,
        "development.activity.start",
        activity_id=ref,
        model_ids=models or ["skills"],
        kind="practice",
        duration_sec=duration,
    )
    assert result.ok, result


def measure(world, ref, actor="resident"):
    result = call(
        world,
        "development.measure",
        actor=actor,
        measurement_id=ref,
        model_id="skills",
        subject_ref="resident",
    )
    assert result.ok, result
    return query(world, "development.measurement.read", measurement_id=ref)[
        "measurement"
    ]


def consent(world, principal="resident"):
    return call(
        world,
        "authority.grant",
        actor=principal,
        grant_id="measure:" + principal,
        principal_ref=principal,
        delegate_ref="school",
        permission="development.measure",
        resource_ref="identity:resident",
        expires_at="",
        constraints={},
    )


def test_effort_requires_elapsed_time_reading_is_pure_and_early_end_keeps_work():
    world = build()
    model(world)
    start(world)
    assert call(world, "development.activity.finish", activity_id="practice").ok
    assert measure(world, "before")["value"] == 10
    before = deepcopy(world.snapshot())
    for _ in range(3):
        activity = query(world, "development.activity.read", activity_id="practice")[
            "activity"
        ]
        assert activity["status"] == "in_progress" and "rates" not in activity
    assert world.snapshot() == before
    assert not call(
        world,
        "development.activity.start",
        activity_id="overlap",
        model_ids=["skills"],
        kind="practice",
        duration_sec=60,
    ).ok
    world.settle_until(1800)
    assert measure(world, "midway")["value"] == 15
    assert call(world, "development.activity.cancel", activity_id="practice").ok
    assert measure(world, "cancelled")["value"] == 15
    world.settle_until(3600)
    assert measure(world, "later")["value"] == 15
    assert (
        world.get_system("resources").hold_record("development:practice")["status"]
        == "released"
    )
    assert world.kernel.scheduler.next_due_sec() is None


def test_decay_is_analytic_and_shared_time_prevents_parallel_multi_model_effort():
    world = build()
    model(world, decay_per_day=math.log(2))
    model(world, model_id="fitness", name="训练适应", unit="index")
    start(world, duration=3600, models=["skills", "fitness"])
    world.settle_until(3600)
    value = measure(world, "after")["value"]
    world.settle_until(90000)
    assert measure(world, "rested")["value"] == pytest.approx(10 + (value - 10) / 2)
    assert world.kernel.scheduler.next_due_sec() is None
    # Multiple independent dimensions were driven by one real activity interval.
    state = world.get_system("development")
    fitness = state.profiles[state.profile_key("fitness", "resident")]
    assert fitness["value"] == 20
    assert len(world.get_system("resources").holds) == 1


def test_official_measurement_requires_subject_consent_then_assessment_requires_publication():
    world = build()
    model(world, self_measurement=False, measurement_bias=2, measurement_error=1)
    before = deepcopy(world.snapshot())
    assert not call(
        world,
        "development.measure",
        measurement_id="self-issued",
        model_id="skills",
        subject_ref="resident",
    ).ok
    assert not call(
        world,
        "development.measure",
        actor="school",
        measurement_id="unconsented",
        model_id="skills",
        subject_ref="resident",
    ).ok
    assert world.snapshot() == before
    assert consent(world, "someone-else").ok
    assert not call(
        world,
        "development.measure",
        actor="school",
        measurement_id="wrong-person",
        model_id="skills",
        subject_ref="resident",
    ).ok
    assert consent(world).ok
    observed = measure(world, "official", actor="school")
    assert 11 <= observed["value"] <= 13
    assert (
        query(
            world,
            "development.measurement.read",
            actor="stranger",
            measurement_id="official",
        )["measurement"]
        is None
    )
    assert not call(
        world,
        "development.assessment.prepare",
        assessment_id="forged",
        measurement_id="official",
    ).ok
    assert call(
        world,
        "development.assessment.prepare",
        actor="school",
        assessment_id="exam",
        measurement_id="official",
    ).ok
    assert (
        query(world, "development.assessment.read", assessment_id="exam")["assessment"]
        is None
    )
    owner = world.get_system("development")
    assert not owner.evidence("exam", 1)["valid"]
    assert call(
        world, "development.assessment.publish", actor="school", assessment_id="exam"
    ).ok
    assessment = query(world, "development.assessment.read", assessment_id="exam")[
        "assessment"
    ]
    assert assessment["score"] == observed["value"] and not assessment["passed"]
    assert owner.evidence("exam", 1)["valid"]
    assert call(
        world,
        "development.assessment.revoke",
        actor="school",
        assessment_id="exam",
        reason="测量设备复核",
    ).ok
    assert not owner.evidence("exam", 1)["valid"]


def test_self_measurement_cannot_be_relabelled_official_and_records_expire():
    world = build()
    model(world)
    measure(world, "self")
    assert not call(
        world,
        "development.assessment.prepare",
        actor="school",
        assessment_id="fake",
        measurement_id="self",
    ).ok
    assert consent(world).ok
    measure(world, "official", actor="school")
    assert call(
        world,
        "development.assessment.prepare",
        actor="school",
        assessment_id="exam",
        measurement_id="official",
    ).ok
    assert call(
        world, "development.assessment.publish", actor="school", assessment_id="exam"
    ).ok
    world.settle_until(86400)
    assert not world.get_system("development").evidence("exam", 1)["valid"]
    assert not call(
        world,
        "development.assessment.prepare",
        actor="school",
        assessment_id="expired",
        measurement_id="official",
    ).ok


def test_rejected_effort_invalidates_world_and_new_world_replays_sampling():
    world = build()
    model(world, measurement_error=3)
    before = deepcopy(world.snapshot())
    base_position = world.kernel.event_store.position

    def rejected(tx):
        tx.command(
            envelope(
                "development.activity.start",
                activity_id="rolled-back",
                model_ids=["skills"],
                kind="practice",
                duration_sec=3600,
            )
        )
        raise CommandRejected(
            "later_rejected", "another business resource was unavailable"
        )

    result = world.kernel.execute_transaction(rejected)
    assert not result.ok and result.error_code == "service_unavailable"
    assert_failed_world(world)
    world = build()
    model(world, measurement_error=3)
    world.restore(before)
    start(world)
    world.settle_until(1800)
    measure(world, "mid")
    snapshot = deepcopy(world.snapshot())
    restored, replay = build(), build()
    restored.restore(snapshot)
    replay_domain_tail(replay, before, world.kernel.event_store.tail(base_position))
    for other in (restored, replay):
        assert (
            other.get_system("development").snapshot()
            == world.get_system("development").snapshot()
        )
        assert other.rng.state() == world.rng.state()
        other.settle_until(3600)
        measure(other, "finished")
    assert (
        restored.get_system("development").snapshot()
        == replay.get_system("development").snapshot()
    )
    assert restored.rng.state() == replay.rng.state()



def test_rejected_completion_invalidates_world_and_new_world_restores_valid_state():
    world = build()
    model(world, measurement_error=3)
    start(world)
    world.settle_until(1800)
    before = deepcopy(world.snapshot())

    def rejected(tx):
        tx.command(envelope('development.activity.cancel', activity_id='practice'))
        tx.command(envelope('development.measure', measurement_id='cancelled-read', model_id='skills', subject_ref='resident'))
        raise CommandRejected('later_rejected', 'downstream business validation')

    result = world.kernel.execute_transaction(rejected)
    assert not result.ok and result.error_code == 'service_unavailable'
    assert_failed_world(world)
    world = build()
    model(world)
    world.restore(before)
    world.settle_until(3600)
    assert world.get_system('development').activities['practice']['status'] == 'completed'
