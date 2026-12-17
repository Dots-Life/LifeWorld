"""Shared capacity admission is finite, ordered, releasable and replayable."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy

from lifeworld.core.world import World
from lifeworld.domain.capacity import CapacitySystem
from lifeworld.domain.cases import CaseManagementSystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.kernel import CommandEnvelope


def world(capacity=3):
    current = World(seed=42)
    current.register_system(ResourceSystem(current.ctx))
    owner = current.register_system(CapacitySystem(current.ctx))
    owner.add_resource("desk", "office", "review", capacity, service_minutes=1)
    return current


def execute(current, name, **payload):
    return current.kernel.execute_batch(
        (CommandEnvelope(name, payload, actor_ref="resident", source="app:office"),)
    )


def request(current, name, quantity):
    result = execute(
        current,
        "capacity.request",
        resource_id="desk",
        reservation_id=name,
        quantity=quantity,
    )
    assert result.ok, result


def release(current, name):
    result = execute(
        current, "capacity.release", resource_id="desk", reservation_id=name
    )
    assert result.ok, result
    current.sync()


def test_fifo_admission_uses_ledger_without_polling_and_cannot_jump_queue():
    current = world()
    capacity, resources = (
        current.get_system("capacity"),
        current.get_system("resources"),
    )
    request(current, "large-first", 2)
    request(current, "large-second", 2)
    request(current, "small-third", 1)
    current.sync()
    assert capacity.get("desk")["allocated"] == {"large-first": 2}
    assert resources.available("capacity:desk", "office") == 1
    assert current.kernel.scheduler.next_due_sec() is None
    assert not execute(
        current,
        "capacity.reserve",
        resource_id="desk",
        reservation_id="jump",
        quantity=1,
    ).ok
    release(current, "large-first")
    assert capacity.get("desk")["allocated"] == {"large-second": 2, "small-third": 1}
    assert resources.available("capacity:desk", "office") == 0
    release(current, "large-second")
    release(current, "small-third")
    release(current, "small-third")
    assert capacity.available("desk") == 3
    assert not capacity.get("desk")["queue"]
    assert current.kernel.scheduler.next_due_sec() is None
    assert all(row["status"] == "released" for row in resources.holds.values())


def test_queue_withdrawal_oversize_and_restore_preserve_facts():
    current = world(1)
    before = current.snapshot()
    request(current, "first", 1)
    request(current, "withdraw", 1)
    request(current, "last", 1)
    current.sync()
    release(current, "withdraw")
    snapshot = deepcopy(current.snapshot())
    failed = execute(
        current,
        "capacity.request",
        resource_id="desk",
        reservation_id="impossible",
        quantity=2,
    )
    assert not failed.ok and failed.error_code == "invalid_capacity_request"
    assert current.snapshot() == snapshot
    restored = world(1)
    restored.restore(snapshot)
    replay = world(1)
    replay_domain_tail(replay, before, current.kernel.event_store.tail(-1))
    for other in (restored, replay):
        assert (
            other.get_system("capacity").snapshot()
            == current.get_system("capacity").snapshot()
        )
        assert (
            other.get_system("resources").snapshot()
            == current.get_system("resources").snapshot()
        )
        release(other, "first")
        assert other.get_system("capacity").get("desk")["allocated"] == {"last": 1}


def test_review_clock_starts_after_owner_grant_and_releases_before_next_review():
    current = world(1)
    cases = current.register_system(CaseManagementSystem(current.ctx))
    cases.add_workflow(
        "review",
        "Review",
        required_documents=[],
        review_seconds=10,
        review_resource_id="desk",
    )
    for cid in ("a", "b", "c"):
        assert execute(current, "case.create", case_id=cid, workflow_id="review").ok
        assert execute(current, "case.submit", case_id=cid).ok
        assert cases.cases[cid]["status"] == "queued"
    current.sync()
    assert [cases.cases[cid]["status"] for cid in ("a", "b", "c")] == [
        "under_review",
        "queued",
        "queued",
    ]
    assert not execute(current, "case.review.complete", case_id="a", attempt=1).ok
    for at, done in ((10, "a"), (20, "b"), (30, "c")):
        current.clock.skip_to(at)
        current.sync()
        assert cases.cases[done]["status"] == "approved"
    assert current.get_system("capacity").available("desk") == 1
    assert current.kernel.scheduler.next_due_sec() is None
    grants = [
        e
        for e in current.kernel.event_store.events()
        if e["type"] == "CapacityReserved"
    ]
    assert len(grants) == 3
    assert all(e["source"] == "system:capacity" for e in grants)


def test_reservation_aliases_share_ledger_and_queue_wakes_at_finite_boundary():
    from lifeworld.domain.reservations import ReservationSystem

    current = world(1)
    reservations = current.register_system(ReservationSystem(current.ctx))
    for name in ("portal-a", "portal-b"):
        reservations.add_resource(
            name,
            "office",
            name,
            capacity=1,
            attributes={"ledger_resource_id": "capacity:desk"},
        )
    result = execute(
        current,
        "reservation.create",
        resource_id="portal-a",
        reservation_id="visit",
        start_sec=10,
        end_sec=100,
        add_to_calendar=False,
    )
    assert result.ok, result
    assert not reservations.available("portal-b", 20, 30)
    assert reservations.available("portal-b", 100, 150)
    before = deepcopy(current.snapshot())
    assert not execute(
        current,
        "reservation.create",
        resource_id="portal-b",
        reservation_id="conflict",
        start_sec=20,
        end_sec=30,
        add_to_calendar=False,
    ).ok
    assert current.snapshot() == before
    request(current, "indefinite-service", 1)
    current.sync()
    assert current.get_system("capacity").get("desk")["allocated"] == {}
    assert current.kernel.scheduler.next_due_sec() == 100
    current.clock.skip_to(100)
    current.sync()
    assert current.get_system("capacity").allocation("desk", "indefinite-service") == 1
    assert not reservations.available("portal-b", 100, 150)
    release(current, "indefinite-service")
    assert reservations.available("portal-b", 100, 150)


def test_cancellation_releases_the_same_window_and_wakes_queued_work():
    from lifeworld.domain.reservations import ReservationSystem

    current = world(1)
    reservations = current.register_system(ReservationSystem(current.ctx))
    reservations.add_resource(
        "portal", "office", "Desk", attributes={"ledger_resource_id": "capacity:desk"}
    )
    assert execute(
        current,
        "reservation.create",
        resource_id="portal",
        reservation_id="visit",
        start_sec=10,
        end_sec=100,
        add_to_calendar=False,
    ).ok
    request(current, "next", 1)
    current.sync()
    assert execute(current, "reservation.cancel", reservation_id="visit").ok
    current.sync()
    assert current.get_system("capacity").allocation("desk", "next") == 1
    assert (
        current.get_system("resources").windows["reservation:visit"]["status"]
        == "released"
    )
