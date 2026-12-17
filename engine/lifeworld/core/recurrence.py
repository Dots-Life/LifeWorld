"""Indexed civil-time recurrence. Reading an occurrence never schedules work."""

from calendar import monthrange
from datetime import datetime, timedelta

from .business_time import local_instant

RECURRENCE_FIELDS = {
    "anchor_at": {"type": "string", "minLength": 1},
    "calendar_ref": {"type": "string", "minLength": 1},
    "unit": {"type": "string", "enum": ["day", "week", "month"]},
    "interval": {"type": "integer", "minimum": 1, "maximum": 120},
    "periods": {"type": "integer", "minimum": 1, "maximum": 1200},
    "missing_day": {"type": "string", "enum": ["skip", "last_day"]},
    "business_day": {"type": "string", "enum": ["none", "following", "preceding"]},
}
RECURRENCE_SCHEMA = {
    "type": "object",
    "properties": RECURRENCE_FIELDS,
    "required": list(RECURRENCE_FIELDS),
    "additionalProperties": False,
}


def occurrence(rule, index, calendar, parse_datetime):
    """Nominal index is stable even when a date is skipped or adjusted twice."""
    if type(index) is not int or not 0 <= index < rule["periods"]:
        raise ValueError("recurrence index is outside the declared finite term")
    anchor = parse_datetime(rule["anchor_at"], label="anchor_at").astimezone(
        calendar.timezone
    )
    if anchor.microsecond:
        raise ValueError("recurrence uses whole-second precision")
    count = index * rule["interval"]
    if rule["unit"] == "month":
        absolute = anchor.year * 12 + anchor.month - 1 + count
        year, month = divmod(absolute, 12)
        month += 1
        last = monthrange(year, month)[1]
        if anchor.day > last and rule["missing_day"] == "skip":
            return None
        day = anchor.date().replace(year=year, month=month, day=min(anchor.day, last))
    else:
        day = anchor.date() + timedelta(
            days=count * (7 if rule["unit"] == "week" else 1)
        )
    calendar.classify(day)
    adjustment = rule["business_day"]
    if adjustment != "none":
        for _ in range(367):
            if calendar.classify(day)["is_working_day"]:
                break
            day += timedelta(days=1 if adjustment == "following" else -1)
        else:
            raise ValueError("recurrence adjustment exceeds 366 civil days")
    return local_instant(
        datetime.combine(day, anchor.timetz().replace(tzinfo=None)), calendar.timezone
    )
