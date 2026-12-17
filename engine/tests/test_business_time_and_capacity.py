"""Cross-domain time/occupancy contracts: no weather or task-success scripts."""

from tests.kernel_replay import replay_domain_tail

from tests.failstop_assertions import assert_failed_world
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelPort,
)
from lifeworld.authoring.contracts import capability
from lifeworld.core.business_time import (
    BusinessCalendar,
    OpeningSchedule,
    validate_opening_hours,
)
from lifeworld.core.clock import WorldClock
from lifeworld.core.world import World
from lifeworld.domain.institutions import InstitutionSystem
from lifeworld.domain.organizations import OrganizationSystem
from lifeworld.domain.reservations import ReservationSystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.domain.temporal import TemporalSystem
from lifeworld.kernel import CommandEnvelope, CommandRejected

ROOT = Path(__file__).resolve().parents[1]
EPOCH = datetime.fromisoformat("2026-09-04T00:00:00+08:00")  # Friday
OVERLAY = ROOT / "tests/fixtures/business-calendar.json"


def calendar_record():
    return json.loads(OVERLAY.read_text())


def world_at(epoch=EPOCH):
    world = World(seed=31, epoch=epoch)
    for kind in (
        TemporalSystem,
        OrganizationSystem,
        InstitutionSystem,
        ResourceSystem,
        ReservationSystem,
    ):
        world.register_system(kind(world.ctx))
    world.get_system("temporal").add_calendar(**calendar_record())
    return world


def run(world, kind, payload, actor="resident"):
    return world.kernel.execute_batch(
        (CommandEnvelope(kind, payload, actor_ref=actor, source="system:test"),)
    )


def query(world, name, payload):
    contract = capability(name)
    contract.validate_input(payload)
    port = KernelPort(
        world.kernel,
        AppPermissionProfile("daily-planner", kernel=(KernelCapabilityGrant(name),)),
        "resident",
    )
    result = port.query(name, payload)
    if result.ok:
        contract.validate_output(result.result)
    return result


def book(world, name, start, end, *, resource="shared-room", actor="resident"):
    return run(
        world,
        "reservation.create",
        {
            "reservation_id": name,
            "resource_id": resource,
            "start_sec": start,
            "end_sec": end,
            "add_to_calendar": False,
        },
        actor,
    )


def test_public_calendar_context_business_deadline_and_read_purity():
    world = world_at()
    owner = world.get_system("temporal")
    before, rng = deepcopy(owner.snapshot()), deepcopy(world.rng.state())
    payload = {
        "calendar_ref": "calendar:community-services",
        "at": "2026-09-05T09:00:00+08:00",
    }
    saturday = query(world, "temporal.now.read", payload)
    assert saturday.ok
    assert saturday.result["weekday"] == 5
    assert saturday.result["is_weekend"] and saturday.result["is_working_day"]
    assert saturday.result["observance"] == "社区周六服务日"
    assert "world_sec" not in saturday.result
    assert query(world, "temporal.now.read", payload).result == saturday.result
    default = query(world, "temporal.now.read", {"at": payload["at"]}).result
    assert not default["is_working_day"]
    assert "未配置节假日" in default["calendar_name"]
    due = query(
        world,
        "temporal.business_days.add",
        {
            "calendar_ref": "calendar:community-services",
            "start_at": "2026-09-04T17:30:00+08:00",
            "days": 2,
        },
    )
    assert due.ok and due.result["due_at"] == "2026-09-08T17:30:00+08:00"
    assert (
        query(
            world,
            "temporal.calendar.read",
            {"calendar_ref": "calendar:community-services"},
        ).result["calendar"]
        == calendar_record()
    )
    assert owner.snapshot() == before and world.rng.state() == rng


@pytest.mark.parametrize(
    "name,payload,code",
    [
        (
            "temporal.now.read",
            {"calendar_ref": "calendar:missing"},
            "calendar_not_found",
        ),
        (
            "temporal.now.read",
            {
                "calendar_ref": "calendar:community-services",
                "at": "2027-01-01T00:00:00+08:00",
            },
            "invalid_calendar_time",
        ),
        (
            "temporal.business_days.add",
            {"days": 1, "start_at": "2026-09-04T00:00:00"},
            "invalid_calendar_time",
        ),
    ],
)
def test_unknown_calendars_uncovered_dates_and_naive_times_reject_without_fault(
    name, payload, code
):
    world = world_at()
    result = query(world, name, payload)
    assert not result.ok and result.error_code == code
    assert world.kernel.status == "RUNNING"


def test_deadline_instant_is_independent_of_display_timezone():
    world = world_at()
    due = query(
        world, "temporal.deadline.status", {"due_at": "2026-09-03T16:00:00+00:00"}
    )
    assert due.ok and due.result["remaining_sec"] == 0 and not due.result["overdue"]
    world.clock.skip_to(1)
    assert query(
        world, "temporal.deadline.status", {"due_at": EPOCH.isoformat()}
    ).result["overdue"]


@pytest.mark.parametrize("owner", ["organizations", "institutions", "reservations"])
def test_owners_share_working_day_and_explicit_closure_rules(owner):
    world = world_at()
    system = world.get_system(owner)
    hours = {
        "calendar_ref": "calendar:community-services",
        "working_day": [[8, 17]],
        "non_working_day": [],
        "2026-09-08": [[10, 12]],
    }
    if owner == "reservations":
        system.add_resource("venue", "provider", "场地", opening_hours=hours)

        def available(sec):
            return system.available("venue", sec, sec + 60)
    else:
        system.add("venue", "服务场地", "community", opening_hours=hours)

        def available(sec):
            return system.is_open("venue", sec)

    def second(text):
        return world.clock.sec_of(text)

    assert available(second("2026-09-05T09:00:00+08:00"))
    assert not available(second("2026-09-07T09:00:00+08:00"))
    assert not available(second("2026-09-08T09:00:00+08:00"))
    assert available(second("2026-09-08T10:00:00+08:00"))
    assert not available(second("2026-09-08T12:00:00+08:00"))


def test_overnight_hours_and_explicit_date_closure_replace_incoming_night():
    world = world_at()
    resources = world.get_system("reservations")
    resources.add_resource(
        "shared-room", "provider", "夜间自习室", opening_hours={"default": [[22, 2]]}
    )
    at = world.clock.sec_of
    start, end = at("2026-09-04T23:00:00+08:00"), at("2026-09-05T02:00:00+08:00")
    assert book(world, "study", start, end).ok
    assert not resources.available("shared-room", end - 1, end + 1)
    resources.add_resource(
        "closed-night",
        "provider",
        "施工关闭",
        opening_hours={"default": [[22, 2]], "2026-09-05": []},
    )
    assert not resources.available("closed-night", start, end)
    assert resources.available("closed-night", start, at("2026-09-05T00:00:00+08:00"))


def test_multiday_hotel_booking_and_local_breaks():
    world = world_at()
    resources = world.get_system("reservations")
    resources.add_resource(
        "hotel-room", "hotel", "连续房晚", opening_hours={"default": [[0, 24]]}
    )
    result = run(
        world,
        "reservation.book",
        {
            "reservation_id": "trip",
            "resource_id": "hotel-room",
            "start_at": "2026-09-04T14:00:00+08:00",
            "duration_minutes": 3 * 24 * 60,
            "add_to_calendar": False,
        },
    )
    assert result.ok
    resources.add_resource(
        "gym",
        "fitness-center",
        "课程室",
        opening_hours={"default": [[8, 12], [13, 21]]},
    )
    assert not resources.available("gym", 11 * 3600, 14 * 3600)
    resources.add_resource(
        "short", "provider", "短时面试", attributes={"max_booking_duration_minutes": 60}
    )
    assert not resources.available("short", 3600, 7201)


def test_institution_next_open_uses_window_boundaries_and_never_invents_opening():
    world = world_at()
    institutions = world.get_system("institutions")
    institutions.add(
        "office",
        "办事处",
        "office",
        opening_hours={"weekday": [[9.5, 17]], "weekend": []},
    )
    before_open = 9 * 3600 + 7
    assert institutions.next_open_sec("office", before_open) == 9 * 3600 + 30 * 60
    institutions.add("closed", "暂停营业", "office", opening_hours={})
    with pytest.raises(CommandRejected, match="no opening"):
        institutions.next_open_sec("closed", 0)


def test_disjoint_existing_bookings_are_counted_by_peak_and_cancellation_releases_only_its_slot():
    world = world_at()
    resources = world.get_system("reservations")
    resources.add_resource("shared-room", "center", "面试与团建共用场地", capacity=2)
    assert book(world, "interview", 3600, 7200, actor="candidate").ok
    assert book(world, "team", 7200, 10800, actor="organizer").ok
    assert resources.available("shared-room", 3600, 10800)
    assert book(world, "study", 3600, 10800, actor="student").ok
    assert not resources.available("shared-room", 3600, 10800)
    assert run(
        world, "reservation.cancel", {"reservation_id": "interview"}, "candidate"
    ).ok
    assert resources.available("shared-room", 3600, 7200)
    assert not resources.available("shared-room", 7200, 10800)
    repeated = run(
        world, "reservation.cancel", {"reservation_id": "interview"}, "candidate"
    )
    assert not repeated.ok
    assert resources.reservations["study"]["status"] == "booked"


def test_later_background_peak_blocks_booking_even_with_non_midnight_epoch():
    world = world_at(datetime.fromisoformat("2026-09-04T08:30:00+08:00"))
    resources = world.get_system("reservations")
    resources.add_resource("shared-room", "center", "课程室", capacity=2)
    result = run(
        world,
        "reservation.background.pressure",
        {
            "resource_id": "shared-room",
            "base_occupancy": 1,
            "hour_profile": {"8": 0, "9": 1},
            "process_id": "course-demand",
        },
    )
    assert result.ok
    before, rng = deepcopy(resources.snapshot()), deepcopy(world.rng.state())
    assert resources.available("shared-room", 0, 1800)
    assert not resources.available("shared-room", 0, 3600)
    assert not resources.available("shared-room", 0, 3600)
    assert resources.snapshot() == before and world.rng.state() == rng


def test_competing_resources_fault_then_replay_valid_history_in_new_world():
    world = world_at()
    reservations = world.get_system("reservations")
    reservations.add_resource("shared-room", "center", "场地", capacity=1)
    before = world.snapshot()
    commands = tuple(
        CommandEnvelope(
            "reservation.create",
            {
                "reservation_id": name,
                "resource_id": "shared-room",
                "start_sec": 3600,
                "end_sec": 7200,
                "add_to_calendar": False,
            },
            actor_ref=name,
            source="system:test",
        )
        for name in ("candidate", "team")
    )

    def competing_reservations(transaction):
        for command in commands:
            transaction.command(command)
        return {}

    rejected = world.kernel.execute_transaction(competing_reservations)
    assert not rejected.ok and rejected.error_code == "service_unavailable"
    assert_failed_world(world)
    world = world_at()
    world.restore(before)
    reservations = world.get_system("reservations")
    assert book(world, "meeting", 3600, 7200).ok
    checkpoint = world.snapshot()
    offset = world.kernel.event_store.position
    assert run(world, "reservation.cancel", {"reservation_id": "meeting"}).ok
    restored = world_at()
    replay_domain_tail(restored, checkpoint, world.kernel.event_store.tail(offset))
    assert restored.get_system("reservations").snapshot() == reservations.snapshot()
    assert (
        restored.get_system("temporal").snapshot()
        == world.get_system("temporal").snapshot()
    )
    assert restored.get_system("reservations").available("shared-room", 3600, 7200)


def test_absolute_clock_and_civil_workday_deadline_survive_dst_change():
    zone = ZoneInfo("America/New_York")
    clock = WorldClock(
        epoch=datetime(2026, 3, 8, 1, 30, tzinfo=zone), timezone_name=zone
    )
    assert clock.at(3600).hour == 3
    assert clock.sec_of(clock.at(3600)) == 3600
    world = world_at()
    calendar = calendar_record()
    calendar.update(
        calendar_id="calendar:new-york", timezone="America/New_York", exceptions={}
    )
    world.get_system("temporal").add_calendar(**calendar)
    due = query(
        world,
        "temporal.business_days.add",
        {
            "calendar_ref": "calendar:new-york",
            "start_at": "2026-03-06T09:00:00-05:00",
            "days": 1,
        },
    )
    assert due.ok and due.result["due_at"] == "2026-03-09T09:00:00-04:00"
    nonexistent = OpeningSchedule(
        {"default": [[2.5, 4]]},
        zone=zone,
        classify=lambda day: {"is_working_day": True},
    )
    with pytest.raises(ValueError, match="nonexistent"):
        nonexistent.windows_on(datetime(2026, 3, 8).date())


@pytest.mark.parametrize(
    "hours",
    [
        {"someday": [[9, 17]]},
        {"default": [[24, 2]]},
        {"default": [[9, 9]]},
        {"default": [[True, 2]]},
        {"default": [[0, float("nan")]]},
        {"timezone": "Mars/City"},
        {"calendar_ref": "missing"},
    ],
)
def test_invalid_opening_contracts_fail_closed(hours):
    with pytest.raises(ValueError):
        validate_opening_hours(hours)


def test_bad_calendar_definitions_are_rejected():
    value = calendar_record()
    value["exceptions"]["2027-01-01"] = {"working": False, "name": "unknown"}
    with pytest.raises(ValueError, match="coverage"):
        BusinessCalendar.from_mapping(value)
    value = calendar_record()
    value["working_weekdays"] = [True]
    with pytest.raises(ValueError, match="weekday"):
        BusinessCalendar.from_mapping(value)
