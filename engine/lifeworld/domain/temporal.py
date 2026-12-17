"""Owner of content-declared civil calendars and pure deadline projections."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta

from ..core.base_system import BaseSystem
from ..core.business_time import BusinessCalendar, DEFAULT_CALENDAR_ID, UTC, local_instant
from ..kernel import CommandRejected
from ..core.recurrence import RECURRENCE_SCHEMA, occurrence
from ..authoring.schema import validate_value


class TemporalSystem(BaseSystem):
    name = 'temporal'

    def __init__(self, ctx):
        super().__init__(ctx)
        self.calendars = {}

    def register(self):
        registry = self.ctx.kernel.registry
        registry.register_query('temporal.now.read', self._query_now)
        registry.register_query('temporal.business_days.add', self._query_add_business_days)
        registry.register_query('temporal.deadline.status', self._query_deadline)
        registry.register_query('temporal.calendar.read', self._query_calendar)
        registry.register_query('temporal.recurrence.read', self._query_recurrence)

    def add_calendar(self, **record):
        """Build initializer; current runtime cannot silently rewrite calendars."""
        calendar = BusinessCalendar.from_mapping(record)
        if record['calendar_id'] == DEFAULT_CALENDAR_ID:
            raise ValueError('the explicit weekday-only calendar cannot be replaced')
        self.calendars[record['calendar_id']] = deepcopy(calendar.data)

    def get_calendar(self, ref=DEFAULT_CALENDAR_ID):
        if type(ref) is not str or not ref.startswith('calendar:') or ref == 'calendar:':
            raise CommandRejected('calendar_not_found', 'calendar_ref must use calendar: namespace')
        if ref == DEFAULT_CALENDAR_ID:
            # This is explicitly a weekly convention, not a national holiday
            # database. Its timezone is supplied by the current World.
            zone = self.ctx.clock.timezone
            name = getattr(zone, 'key', str(zone))
            data = {'calendar_id': ref, 'name': '周一至周五（未配置节假日）',
                    'timezone': name, 'working_weekdays': [0, 1, 2, 3, 4],
                    'exceptions': {}, 'valid_from': '0001-01-01', 'valid_until': '9999-12-31'}
            return _WeeklyCalendar(data, zone)
        data = self.calendars.get(ref)
        if data is None:
            raise CommandRejected('calendar_not_found', f'unknown calendar: {ref}')
        return BusinessCalendar(deepcopy(data))

    def _moment(self, payload, field):
        return self.ctx.clock.parse_datetime(payload[field], label=field) if field in payload else self.ctx.clock.now()

    def _query_now(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        calendar = self.get_calendar(payload.get('calendar_ref', DEFAULT_CALENDAR_ID))
        try:
            now = self._moment(payload, 'at').astimezone(calendar.timezone)
            return {'now': now.isoformat(), 'local_date': now.date().isoformat(),
                    'weekday': now.weekday(), 'is_weekend': now.weekday() >= 5,
                    'calendar_ref': calendar.data['calendar_id'], 'calendar_name': calendar.data['name'],
                    'timezone': calendar.data['timezone'], **calendar.classify(now.date())}
        except (ValueError, OverflowError) as exc:
            raise CommandRejected('invalid_calendar_time', str(exc)) from exc

    def _query_add_business_days(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        calendar = self.get_calendar(payload.get('calendar_ref', DEFAULT_CALENDAR_ID))
        days = payload.get('days', 0)
        if type(days) is not int or not 0 <= days <= 3660:
            raise CommandRejected('invalid_business_days', 'days must be an integer in 0..3660')
        try:
            start = self._moment(payload, 'start_at').astimezone(calendar.timezone)
            day = start.date()
            calendar.classify(day)
            added = 0
            for _ in range(36601):
                if added == days:
                    break
                day += timedelta(days=1)
                if calendar.classify(day)['is_working_day']:
                    added += 1
            else:
                raise ValueError('business-day search exceeds 36600 civil days')
            due = start if days == 0 else local_instant(datetime.combine(day, start.timetz().replace(tzinfo=None)), calendar.timezone)
            return {'days': days, 'start_at': start.isoformat(), 'due_at': due.isoformat(),
                    'calendar_ref': calendar.data['calendar_id']}
        except (ValueError, OverflowError) as exc:
            raise CommandRejected('invalid_calendar_time', str(exc)) from exc

    def _query_deadline(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        try:
            due = self.ctx.clock.parse_datetime(payload['due_at'], label='due_at')
        except (KeyError, ValueError) as exc:
            raise CommandRejected('invalid_deadline', str(exc)) from exc
        remaining = (due.astimezone(UTC) - self.ctx.clock.now().astimezone(UTC)).total_seconds()
        return {'due_at': due.isoformat(), 'remaining_sec': max(0, int(remaining)), 'overdue': remaining < 0}

    def _query_calendar(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        return {'calendar': deepcopy(self.get_calendar(payload.get('calendar_ref', DEFAULT_CALENDAR_ID)).data)}

    def recurrence_at(self, rule, index):
        try:
            validate_value(rule, RECURRENCE_SCHEMA, path="recurrence")
            calendar = self.get_calendar(rule["calendar_ref"])
            return occurrence(rule, index, calendar, self.ctx.clock.parse_datetime)
        except (ValueError, OverflowError) as exc:
            raise CommandRejected("invalid_recurrence", str(exc)) from exc

    def _query_recurrence(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        due = self.recurrence_at(payload["rule"], payload["index"])
        return {"index": payload["index"], "due_at": due.isoformat() if due else None}

    def snapshot(self):
        return {'calendars': deepcopy(self.calendars)}

    def restore(self, state):
        rows = state['calendars']
        restored = {}
        for key, value in rows.items():
            calendar = BusinessCalendar.from_mapping(value)
            if key != calendar.data['calendar_id'] or key == DEFAULT_CALENDAR_ID:
                raise ValueError('calendar snapshot identity mismatch')
            restored[key] = deepcopy(calendar.data)
        self.calendars = restored


class _WeeklyCalendar(BusinessCalendar):
    """The named weekday-only convention also supports fixed-offset Worlds."""
    def __init__(self, data, zone):
        super().__init__(data)
        object.__setattr__(self, '_zone', zone)

    @property
    def timezone(self):
        return self._zone
