"""Shared domain access to civil schedules; temporal owns calendar definitions."""
from ..core.business_time import DEFAULT_CALENDAR_ID, OpeningSchedule, timezone_for
from ..kernel import CommandRejected


class _DomainSchedule(OpeningSchedule):
    def _evaluate(self, operation, *args, **kwargs):
        try:
            return getattr(super(), operation)(*args, **kwargs)
        except (ValueError, OverflowError) as exc:
            raise CommandRejected('invalid_calendar_time', str(exc)) from exc

    def covers(self, *args):
        return self._evaluate('covers', *args)

    def is_open(self, *args):
        return self._evaluate('is_open', *args)

    def next_open(self, *args, **kwargs):
        return self._evaluate('next_open', *args, **kwargs)


def opening_schedule(ctx, hours):
    if type(hours) is not dict:
        raise ValueError("opening_hours must be an object")
    ref = hours.get('calendar_ref', DEFAULT_CALENDAR_ID)
    if ref != DEFAULT_CALENDAR_ID:
        if not ctx.has_system('temporal'):
            raise CommandRejected('calendar_not_found', ref)
        calendar = ctx.get_system('temporal').get_calendar(ref)
        zone, classify = calendar.timezone, calendar.classify
    else:
        zone = ctx.clock.timezone
        classify = lambda day: {'is_working_day': day.weekday() < 5, 'observance': ''}
    if 'timezone' in hours:
        if ref != DEFAULT_CALENDAR_ID and hours['timezone'] != calendar.data['timezone']:
            raise ValueError('opening timezone must match its declared business calendar')
        zone = timezone_for(hours['timezone'])
    return _DomainSchedule(hours, zone=zone, classify=classify)
