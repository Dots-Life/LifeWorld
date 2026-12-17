"""Civil work windows supplied by roles, independent of task trigger schedules."""

from worldengine_sdk.business_time import (
    BusinessCalendar,
    OpeningSchedule,
    timezone_for,
    validate_opening_hours,
)


def schedule(value):
    if type(value) is not dict or set(value) != {"timezone", "hours", "calendar"}:
        raise ValueError("Actor availability requires timezone, hours and calendar")
    zone = timezone_for(value["timezone"])
    hours = validate_opening_hours(value["hours"])
    if {"timezone", "calendar_ref"} & set(hours):
        raise ValueError(
            "Actor hours use the availability timezone and embedded calendar"
        )
    calendar = value["calendar"]
    if calendar is not None:
        calendar = BusinessCalendar.from_mapping(calendar)
        if calendar.data["timezone"] != value["timezone"]:
            raise ValueError("Actor availability and calendar timezones differ")
    elif {"working_day", "non_working_day"} & set(hours):
        raise ValueError("Actor working-day windows require an explicit calendar")
    return OpeningSchedule(
        hours,
        zone=zone,
        classify=calendar.classify if calendar else None,
    )


def next_available(actor, clock, now_sec):
    if "availability" not in actor.attributes:
        return now_sec
    value = actor.attributes["availability"]
    windows = schedule(value)
    now = clock.at(now_sec)
    # A finite roster can deliberately leave an actor without a future shift.
    # Preserve its work without creating periodic model calls.
    calendar = value["calendar"]
    max_days = 366
    if calendar is not None:
        from datetime import date

        max_days = (
            date.fromisoformat(calendar["valid_until"])
            - now.astimezone(windows.zone).date()
        ).days
        if max_days < 0:
            raise ValueError("Actor calendar has no coverage for the current date")
    next_time = windows.next_open(now, max_days=max_days)
    return None if next_time is None else clock.sec_of(next_time)
