"""How long real counterparties take to come back to you.

Every app that accepts something and answers later — an underwriter, a visa
centre, a mill cutting a swatch, a factory making a sample — has to decide
*when* the answer lands. Doing that as ``now + days * 24h`` produced two tells
that gave the simulation away:

    the answer always arrived at exactly the same clock time you submitted
    the answer could arrive at 04:00 on a Sunday

Neither happens in life. An insurer quoting "5 个工作日" does not mean 120.000
hours; it means someone gets to your file some working day next week, in
office hours, and the exact moment varies. This module encodes that.

Two shapes, because two kinds of counterparty exist:

- **``business_reply``** — anything a person has to action: underwriting,
  visa adjudication, a quote, a change order. Skips weekends, lands inside
  working hours, and the day count itself has spread.

- **``round_the_clock``** — anything a machine or a network does: parcels
  moving, a payment settling, a dye lot finishing. Runs through nights and
  weekends; only the duration has spread.

Both take the RNG stream of the calling app, so the draw is reproducible under
a fixed seed while still differing between apps and between calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta

# Convenience units — apps read far better as ``3 * DAY`` than ``259200``.
MINUTE = 60
HOUR = 3600
DAY = 86400


def business_reply(rng, start, days, *, spread, calendar, opening_hours):
    """Sample a reply only inside the caller's declared business calendar.

    Calendar and opening data are explicit inputs. No country, weekday pattern
    or office-hours policy belongs to this mechanism.
    """
    from .business_time import BusinessCalendar, OpeningSchedule

    declared = BusinessCalendar.from_mapping(calendar)
    schedule = OpeningSchedule(
        opening_hours, zone=declared.timezone, classify=declared.classify
    )
    days = max(1, int(days))
    wobble = max(1, round(days * float(spread)))
    remaining = max(1, days + rng.randint(-wobble, wobble))
    day = start.astimezone(declared.timezone).date()
    for _ in range(36601):
        day += timedelta(days=1)
        if declared.classify(day)["is_working_day"]:
            remaining -= 1
        if remaining <= 0:
            break
    else:
        raise ValueError("business reply exceeds calendar search limit")
    for _ in range(367):
        windows = schedule.windows_on(day)
        if windows:
            lengths = [int((end - begin).total_seconds()) for begin, end in windows]
            offset = rng.randrange(sum(lengths))
            for (begin, _), length in zip(windows, lengths):
                if offset < length:
                    return (begin + timedelta(seconds=offset)).astimezone(
                        declared.timezone
                    )
                offset -= length
        day += timedelta(days=1)
        declared.classify(day)
    raise ValueError("no declared office opening is available for a business reply")


_DEFAULT_SPREAD = 0.25


def round_the_clock(
    rng, start: datetime, seconds: int, spread: float = _DEFAULT_SPREAD
) -> datetime:
    """When a process that does not keep office hours finishes.

    Parcels move overnight and dye lots finish on Sundays, so no weekday or
    working-hour snapping — just a jittered duration.
    """
    seconds = max(MINUTE, int(seconds))
    wobble = int(seconds * spread)
    actual = seconds + (rng.randint(-wobble, wobble) if wobble else 0)
    return start + timedelta(seconds=max(MINUTE, actual))


def partway(
    rng, start: datetime, end: datetime, lo: float = 0.25, hi: float = 0.6
) -> datetime:
    """A moment somewhere between ``start`` and ``end``.

    Used for interruptions: the underwriter's request for one more document
    surfaces partway through the review, not the instant you file and not the
    moment before the decision.
    """
    span = int((end - start).total_seconds())
    if span <= 0:
        return start
    return start + timedelta(seconds=int(span * rng.uniform(lo, hi)))
