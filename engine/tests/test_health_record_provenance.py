"""Booking, settlement, provider attestation and patient knowledge are distinct."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy

from lifeworld.domain.health import HealthSystem
from lifeworld.core.events import Event
from tests.test_evidence_authority import world as evidence_world
from tests.test_personal_development import call, query


def build():
    world = evidence_world()
    world.register_system(HealthSystem(world.ctx))
    world.get_system("health").define_health("resident", allergies=["peanut"])
    world.get_system("documents").add(
        "record", "resident", "就诊记录", "medical_visit_record", issuer_ref="clinic"
    )
    return world


def consent(world, principal="resident"):
    return call(
        world,
        "authority.grant",
        actor=principal,
        grant_id="consent:" + principal,
        principal_ref=principal,
        delegate_ref="clinic",
        permission="health.visit.record",
        resource_ref="health:resident",
    )


def record(world, **overrides):
    return call(
        world,
        "health.visit.record",
        actor="clinic",
        **{
            **dict(
                visit_id="visit",
                subject_ref="resident",
                document_id="record",
                document_version=1,
                reported_visit_sec=0,
            ),
            **overrides,
        },
    )


def test_booking_and_insurance_never_create_or_relabel_a_visit_and_reads_are_pure():
    world = build()
    before = deepcopy(world.get_system("health").snapshot())
    world.publish_external_event(
        Event(
            "AppointmentMade",
            dict(
                user="resident",
                title="复诊",
                start_sec=60,
                end_sec=120,
                kind="medical_appointment",
                reservation_id="r1",
            ),
            "system:reservations",
            "user",
        )
    )
    world.publish_external_event(
        Event(
            "InsuranceUsed",
            dict(user="resident", covered=90, copay=10, ref="other-bill"),
            "system:payments",
            "system",
        )
    )
    assert world.get_system("health").snapshot() == before
    unknown = world.get_system("health").get_health("unknown")
    unknown["visits"].append({"fake": True})
    assert world.get_system("health").snapshot() == before


def test_patient_consent_actual_issuer_version_and_time_are_verified():
    world = build()
    assert not record(world).ok
    assert consent(world, "stranger").ok
    assert not record(world).ok
    assert consent(world).ok
    assert not record(world, reported_visit_sec=1).ok
    assert not record(world, document_version=2).ok
    assert record(world).ok
    assert not record(world).ok
    assert not record(world, visit_id="duplicate-source").ok
    actual = query(world, "health.visit.read", visit_id="visit")["visit"]
    assert actual["status"] == "attested" and actual["record_currently_valid"]
    assert (
        query(world, "health.visit.read", actor="stranger", visit_id="visit")["visit"]
        is None
    )
    assert call(world, "document.revoke", actor="clinic", document_id="record").ok
    assert not query(world, "health.visit.read", visit_id="visit")["visit"][
        "record_currently_valid"
    ]
    assert (
        world.get_system("health").get_health("resident")["visits"][0]["status"]
        == "attested"
    )


def test_medical_record_tail_replay_preserves_issuer_and_evidence():
    world = build()
    assert consent(world).ok
    baseline = deepcopy(world.snapshot())
    position = world.kernel.event_store.position
    assert record(world).ok
    other = build()
    replay_domain_tail(other, baseline, world.kernel.event_store.tail(position))
    assert query(other, "health.visit.read", visit_id="visit") == query(
        world, "health.visit.read", visit_id="visit"
    )
