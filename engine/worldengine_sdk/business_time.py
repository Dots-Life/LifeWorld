"""Civil calendars and opening windows; no clock mutation or random sampling.

Weekday groups are civil weekdays. Working-day groups use a declared calendar.
Opening windows are half-open and may cross midnight; explicit date schedules
replace the whole date, including a previous day's overnight carry.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
DEFAULT_CALENDAR_ID = "calendar:weekdays"
_GROUPS = {
    "default",
    "weekday",
    "weekend",
    "working_day",
    "non_working_day",
    *(str(i) for i in range(7)),
}


def civil_date(value):
    if type(value) is not str:
        raise ValueError("calendar date must be YYYY-MM-DD")
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError("calendar date must be YYYY-MM-DD")
    return result


def timezone_for(value):
    if type(value) is not str or not value:
        raise ValueError("calendar timezone must be an IANA name")
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown calendar timezone: {value!r}") from exc


@dataclass(frozen=True)
class BusinessCalendar:
    data: dict

    @classmethod
    def from_mapping(cls, value):
        required = {
            "calendar_id",
            "name",
            "timezone",
            "working_weekdays",
            "exceptions",
            "valid_from",
            "valid_until",
        }
        if type(value) is not dict or set(value) != required:
            raise ValueError(
                "business calendar requires exactly " + ", ".join(sorted(required))
            )
        for field in ("calendar_id", "name"):
            if (
                type(value[field]) is not str
                or not value[field].strip()
                or value[field] != value[field].strip()
            ):
                raise ValueError(f"business calendar requires canonical {field}")
        if (
            not value["calendar_id"].startswith("calendar:")
            or value["calendar_id"] == "calendar:"
        ):
            raise ValueError("calendar_id must use calendar: namespace")
        timezone_for(value["timezone"])
        weekdays = value["working_weekdays"]
        if (
            type(weekdays) is not list
            or any(type(day) is not int or not 0 <= day <= 6 for day in weekdays)
            or len(set(weekdays)) != len(weekdays)
        ):
            raise ValueError(
                "working_weekdays must contain unique weekday integers 0..6"
            )
        begin, end = civil_date(value["valid_from"]), civil_date(value["valid_until"])
        if begin > end or (end - begin).days > 36600:
            raise ValueError("calendar coverage must be ordered and at most 36600 days")
        if type(value["exceptions"]) is not dict:
            raise ValueError("calendar exceptions must be an object")
        for key, row in value["exceptions"].items():
            if not begin <= civil_date(key) <= end:
                raise ValueError("calendar exception is outside declared coverage")
            if (
                type(row) is not dict
                or set(row) != {"working", "name"}
                or type(row["working"]) is not bool
                or type(row["name"]) is not str
            ):
                raise ValueError(
                    "calendar exception requires working boolean and name string"
                )
        return cls(deepcopy(value))

    @property
    def timezone(self):
        return timezone_for(self.data["timezone"])

    def classify(self, day):
        if not self.data["valid_from"] <= day.isoformat() <= self.data["valid_until"]:
            raise ValueError(
                f"calendar {self.data['calendar_id']} has no coverage for {day}"
            )
        exception = self.data["exceptions"].get(day.isoformat())
        return {
            "is_working_day": exception["working"]
            if exception
            else day.weekday() in self.data["working_weekdays"],
            "observance": exception["name"] if exception else "",
        }


def validate_opening_hours(value):
    if type(value) is not dict:
        raise ValueError("opening_hours must be an object")
    for key, windows in value.items():
        if type(key) is not str:
            raise ValueError("opening schedule keys must be strings")
        if key == "timezone":
            timezone_for(windows)
            continue
        if key == "calendar_ref":
            if (
                type(windows) is not str
                or not windows.startswith("calendar:")
                or windows == "calendar:"
            ):
                raise ValueError("opening calendar_ref must use calendar: namespace")
            continue
        if key not in _GROUPS:
            civil_date(key)
        if type(windows) is not list:
            raise ValueError("opening windows must be arrays; use [] for closed")
        for window in windows:
            if type(window) is not list or len(window) != 2:
                raise ValueError("opening windows require [start_hour, end_hour]")
            start, end = window
            if any(
                type(x) not in (int, float)
                or not math.isfinite(x)
                or x * 3600 != int(x * 3600)
                for x in window
            ):
                raise ValueError(
                    "opening hours must be finite numbers at whole-second resolution"
                )
            if not 0 <= start < 24 or not 0 <= end <= 24 or start == end:
                raise ValueError(
                    "opening window requires start in [0,24), end in [0,24], and distinct endpoints"
                )
    return deepcopy(value)


def local_instant(naive, zone, *, edge=None):
    """Resolve a civil boundary; never invent a nonexistent local time.

    A repeated opening boundary includes the first occurrence; a closing boundary
    includes the last. A business deadline must be unambiguous.
    """
    candidates = set()
    for fold in (0, 1):
        aware = naive.replace(tzinfo=zone, fold=fold)
        instant = aware.astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == naive:
            candidates.add(instant)
    if not candidates:
        raise ValueError(f"nonexistent local time: {naive.isoformat()}")
    if len(candidates) > 1 and edge is None:
        raise ValueError(f"ambiguous local time: {naive.isoformat()}")
    return (max(candidates) if edge == "end" else min(candidates)).astimezone(zone)


class OpeningSchedule:
    def __init__(self, hours, *, zone, classify):
        self.hours = validate_opening_hours(hours)
        self.zone, self.classify = zone, classify

    def _ranges(self, day):
        hours = self.hours
        if day.isoformat() in hours:
            return hours[day.isoformat()]
        if str(day.weekday()) in hours:
            return hours[str(day.weekday())]
        if {"working_day", "non_working_day"} & set(hours):
            group = (
                "working_day"
                if self.classify(day)["is_working_day"]
                else "non_working_day"
            )
            if group in hours:
                return hours[group]
        group = "weekday" if day.weekday() < 5 else "weekend"
        return hours.get(group, hours.get("default", []))

    def windows_on(self, day):
        midnight = datetime.combine(day, time())
        day_start = local_instant(midnight, self.zone, edge="start").astimezone(UTC)
        day_end = local_instant(
            midnight + timedelta(days=1), self.zone, edge="end"
        ).astimezone(UTC)
        windows = []
        overnight = any(
            end < start
            for key, ranges in self.hours.items()
            if key not in {"timezone", "calendar_ref"}
            for start, end in ranges
        )
        origins = (
            (day - timedelta(days=1), day)
            if overnight and day.isoformat() not in self.hours
            else (day,)
        )
        for origin in origins:
            for start, end in self._ranges(origin):
                start_local = datetime.combine(origin, time()) + timedelta(
                    seconds=int(start * 3600)
                )
                end_local = datetime.combine(origin, time()) + timedelta(
                    seconds=int(end * 3600), days=int(end < start)
                )
                # Avoid resolving boundaries outside this civil day (and an
                # irrelevant calendar coverage day) unless they carry into it.
                if origin != day and end >= start:
                    continue
                begin = max(
                    day_start,
                    local_instant(start_local, self.zone, edge="start").astimezone(UTC),
                )
                finish = min(
                    day_end,
                    local_instant(end_local, self.zone, edge="end").astimezone(UTC),
                )
                if begin < finish:
                    windows.append((begin, finish))
        merged = []
        for begin, finish in sorted(windows):
            if merged and begin <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
            else:
                merged.append((begin, finish))
        return merged

    def covers(self, start, end):
        begin, finish = start.astimezone(UTC), end.astimezone(UTC)
        if begin >= finish:
            return False
        day, last = (
            start.astimezone(self.zone).date(),
            (finish - timedelta(microseconds=1)).astimezone(self.zone).date(),
        )
        cursor = begin
        while day <= last:
            for left, right in self.windows_on(day):
                if right <= cursor:
                    continue
                if left > cursor:
                    return False
                cursor = max(cursor, right)
                if cursor >= finish:
                    return True
            day += timedelta(days=1)
        return False

    def is_open(self, moment):
        instant = moment.astimezone(UTC)
        return any(
            start <= instant < end
            for start, end in self.windows_on(moment.astimezone(self.zone).date())
        )

    def next_open(self, moment, *, max_days=366):
        instant = moment.astimezone(UTC)
        day = moment.astimezone(self.zone).date()
        for offset in range(max_days + 1):
            for start, end in self.windows_on(day + timedelta(days=offset)):
                if end > instant:
                    return max(start, instant).astimezone(self.zone)
        return None
