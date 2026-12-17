"""Real departures, missed connections, occupancy, scarce seats and replay."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy

from lifeworld.core.world import World
from lifeworld.domain.capacity import CapacitySystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.domain.spatial import SpatialSystem
from lifeworld.domain.transit import TransitSystem
from lifeworld.domain.mobility import MobilitySystem
from lifeworld.domain.identity import IdentitySystem
from lifeworld.domain.authority import AuthoritySystem
from lifeworld.domain.development import DevelopmentSystem
from tests.test_personal_development import call, query, model


def build():
    world = World(seed=36)
    for kind in (
        IdentitySystem,
        AuthoritySystem,
        ResourceSystem,
        CapacitySystem,
        SpatialSystem,
        TransitSystem,
        MobilitySystem,
        DevelopmentSystem,
    ):
        world.register_system(kind(world.ctx))
    world.get_system("identity").add_subject("resident", "乘客")
    spatial = world.get_system("spatial")
    for index, name in enumerate(("a", "b", "c")):
        spatial.define_place(name, name, latitude=31, longitude=121 + index * 0.001)
    spatial.locate_entity("resident", "a")
    return world


def trip(world, ref, origin, destination, departure, arrival, seats=1):
    world.get_system("capacity").add_resource(
        "seats:" + ref, "operator", "seats", seats, service_minutes=1
    )
    result = call(
        world,
        "transit.trip.register",
        actor="operator",
        trip_id=ref,
        operator_ref="operator",
        name=ref,
        origin=origin,
        destination=destination,
        mode="rail",
        departure_sec=departure,
        arrival_sec=arrival,
        boarding_lead_sec=0,
        capacity_resource_id="seats:" + ref,
    )
    assert result.ok, result
    assert call(world, "transit.ticket.book", ticket_id="ticket:" + ref, trip_id=ref).ok


def prepare(world, connection=10):
    trip(world, "ab", "a", "b", 10, 100)
    trip(world, "bc", "b", "c", 120, 210)
    result = call(
        world,
        "mobility.itinerary.plan",
        itinerary_id="route",
        ticket_ids=["ticket:ab", "ticket:bc"],
        min_connection_sec=connection,
    )
    assert result.ok, result
    assert call(world, "mobility.itinerary.start", itinerary_id="route").ok


def itinerary(world):
    return query(world, "mobility.itinerary.read", itinerary_id="route")["itinerary"]


def test_two_legs_actual_arrival_shared_time_privacy_and_no_polling():
    world = build()
    model(world)
    prepare(world)
    assert world.get_system("spatial").location_of("resident") == "a"
    assert not call(
        world,
        "development.activity.start",
        activity_id="overlap",
        model_ids=["skills"],
        kind="practice",
        duration_sec=60,
    ).ok
    before = deepcopy(world.snapshot())
    assert (
        query(world, "mobility.itinerary.read", actor="stranger", itinerary_id="route")[
            "itinerary"
        ]
        is None
    )
    assert itinerary(world)["status"] == "in_progress"
    assert world.snapshot() == before
    world.settle_until(10)
    assert itinerary(world)["legs"][0]["status"] == "aboard"
    assert world.get_system("spatial").location_of("resident") is None
    assert not call(world, "mobility.itinerary.cancel", itinerary_id="route").ok
    world.settle_until(100)
    assert world.get_system("spatial").location_of("resident") == "b"
    world.settle_until(210)
    assert itinerary(world)["status"] == "completed"
    assert world.get_system("spatial").location_of("resident") == "c"
    assert (
        world.get_system("resources").hold_record("itinerary:route")["status"]
        == "released"
    )
    assert world.kernel.scheduler.next_due_sec() is None
    assert call(
        world,
        "development.activity.start",
        activity_id="after",
        model_ids=["skills"],
        kind="practice",
        duration_sec=60,
    ).ok


def test_delay_misses_connection_keeps_person_aboard_until_actual_arrival():
    world = build()
    prepare(world)
    world.settle_until(20)
    assert call(
        world,
        "transit.trip.forecast",
        actor="operator",
        trip_id="ab",
        expected_departure_sec=10,
        expected_arrival_sec=180,
        cause_ref="track-inspection",
    ).ok
    world.settle_until(120)
    row = itinerary(world)
    assert row["legs"][0]["status"] == "aboard" and row["legs"][1]["status"] == "missed"
    assert row["status"] == "in_progress"
    assert (
        world.get_system("resources").hold_record("itinerary:route")["status"] == "held"
    )
    assert world.get_system("spatial").location_of("resident") is None
    world.settle_until(180)
    assert itinerary(world)["status"] == "disrupted"
    assert world.get_system("spatial").location_of("resident") == "b"
    assert world.get_system("transit").ticket("ticket:bc")["status"] == "no_show"
    assert itinerary(world)["legs"][0]["actual_arrival_sec"] == 180
    assert world.get_system("transit").trip("ab")["arrival_sec"] == 100


def test_trip_cancellation_is_not_passenger_teleport_or_implicit_refund():
    world = build()
    prepare(world)
    world.settle_until(30)
    assert call(
        world,
        "transit.trip.cancel",
        actor="operator",
        trip_id="bc",
        reason="vehicle_fault",
    ).ok
    world.sync()
    assert itinerary(world)["status"] == "in_progress"
    assert not call(
        world,
        "transit.trip.cancel",
        actor="operator",
        trip_id="ab",
        reason="erase_departure",
    ).ok
    world.settle_until(100)
    assert itinerary(world)["status"] == "disrupted"
    assert world.get_system("spatial").location_of("resident") == "b"
    assert world.get_system("capacity").allocation("seats:bc", "ticket:ticket:bc") == 0


def test_tickets_are_finite_and_unused_booking_is_not_boarding():
    world = build()
    trip(world, "ab", "a", "b", 10, 100)
    before = deepcopy(world.snapshot())
    assert not call(
        world, "transit.ticket.book", actor="other", ticket_id="excess", trip_id="ab"
    ).ok
    assert world.snapshot() == before
    assert not call(
        world,
        "transit.trip.forecast",
        actor="other",
        trip_id="ab",
        expected_departure_sec=10,
        expected_arrival_sec=150,
        cause_ref="fake",
    ).ok
    world.settle_until(10)
    assert world.get_system("transit").ticket("ticket:ab")["status"] == "no_show"
    assert world.get_system("spatial").location_of("resident") == "a"


def test_snapshot_tail_and_equal_time_connection_preserve_actual_history():
    world = build()
    trip(world, "ab", "a", "b", 10, 100)
    trip(world, "bc", "b", "c", 100, 200)
    assert call(
        world,
        "mobility.itinerary.plan",
        itinerary_id="route",
        ticket_ids=["ticket:ab", "ticket:bc"],
        min_connection_sec=0,
    ).ok
    assert call(world, "mobility.itinerary.start", itinerary_id="route").ok
    world.settle_until(30)
    baseline = deepcopy(world.snapshot())
    position = world.kernel.event_store.position
    world.settle_until(100)
    assert itinerary(world)["legs"][1]["status"] == "aboard"
    recovered = build()
    replay_domain_tail(recovered, baseline, world.kernel.event_store.tail(position))
    assert itinerary(recovered) == itinerary(world)
    recovered.settle_until(200)
    world.settle_until(200)
    assert itinerary(recovered) == itinerary(world)
    assert (
        recovered.get_system("spatial").snapshot()
        == world.get_system("spatial").snapshot()
    )


def test_direct_navigation_checks_position_elapsed_time_and_cancel_does_not_teleport(
    monkeypatch,
):
    world = build()
    mobility = world.get_system("mobility")
    monkeypatch.setattr(
        mobility,
        "estimate_route",
        lambda origin, destination, mode: dict(
            origin=origin,
            destination=destination,
            duration_min=2,
            link_durations_min=[1, 1],
        ),
    )
    assert not call(
        world, "mobility.journey.start", journey_id="fake", origin="b", destination="c"
    ).ok
    assert call(
        world, "mobility.journey.start", journey_id="walk", destination="b", mode="walk"
    ).ok
    before = deepcopy(world.get_system("spatial").snapshot())
    assert call(
        world, "mobility.journey.advance", journey_id="walk", step_index=2, step_count=2
    ).ok
    assert world.get_system("spatial").snapshot() == before
    world.settle_until(60)
    assert mobility.journeys["walk"]["status"] == "in_progress"
    assert call(world, "mobility.journey.cancel", journey_id="walk").ok
    current = query(world, "location.current.read")
    assert current["place_id"] is None and current["last_known_place_id"] == "a"
    assert current["uncertainty"]["reason"] == "journey_cancelled"
    assert not call(
        world,
        "mobility.journey.start",
        journey_id="teleport",
        origin="a",
        destination="c",
    ).ok
    world.settle_until(120)
    assert mobility.journeys["walk"]["status"] == "cancelled"
    assert (
        world.get_system("resources").hold_record("journey:walk")["status"]
        == "released"
    )


def test_timetable_never_invents_a_headway_after_service_closes():
    world = build()
    transit = world.get_system("transit")
    service = dict(start_sec=10, end_sec=100, headway_sec=60)
    assert transit._next_departure(71, service) == 86410
