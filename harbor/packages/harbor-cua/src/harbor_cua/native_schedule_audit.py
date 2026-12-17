"""Append-only evidence for Claude's native one-shot and recurring schedules."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo
from harbor.models.trial.outcome import EvidenceFaultError


_MONTHS = {
    name: index
    for index, name in enumerate(
        (
            "JAN",
            "FEB",
            "MAR",
            "APR",
            "MAY",
            "JUN",
            "JUL",
            "AUG",
            "SEP",
            "OCT",
            "NOV",
            "DEC",
        ),
        1,
    )
}
_WEEKDAYS = {
    name: index
    for index, name in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))
}


def _cron_value(value, names, minimum, maximum):
    upper = value.upper()
    if upper in names:
        return names[upper]
    if not value.isdigit():
        raise ValueError("unsupported cron value")
    result = int(value)
    if not minimum <= result <= maximum:
        raise ValueError("cron value outside its range")
    return result


def _cron_field(text, minimum, maximum, *, names=None, sunday=False):
    names = names or {}
    values = set()
    for part in text.split(","):
        base, separator, step_text = part.partition("/")
        step = int(step_text) if separator else 1
        if step < 1:
            raise ValueError("cron step must be positive")
        if base == "*":
            start, stop = minimum, maximum
        elif "-" in base:
            left, right = base.split("-", 1)
            start = _cron_value(left, names, minimum, maximum)
            stop = _cron_value(right, names, minimum, maximum)
        else:
            start = _cron_value(base, names, minimum, maximum)
            stop = maximum if separator else start
        if stop < start:
            raise ValueError("unsupported wrapped cron range")
        values.update(range(start, stop + 1, step))
    if sunday and 7 in values:
        values.discard(7)
        values.add(0)
    return values


def cron_next_occurrence(expression: str, after_ns: int, timezone: str):
    """Return the next numeric five-field cron instant after a World cut."""

    if type(after_ns) is not int or after_ns < 0:
        raise ValueError("cron needs a nonnegative World timestamp")
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("cron needs minute hour day month weekday")
    minutes = _cron_field(fields[0], 0, 59)
    hours = _cron_field(fields[1], 0, 23)
    days = _cron_field(fields[2], 1, 31)
    months = _cron_field(fields[3], 1, 12, names=_MONTHS)
    weekdays = _cron_field(fields[4], 0, 7, names=_WEEKDAYS, sunday=True)
    zone = ZoneInfo(timezone)
    seconds, nanos = divmod(after_ns, 1_000_000_000)
    after = datetime.fromtimestamp(seconds, zone).replace(microsecond=nanos // 1000)
    all_days = set(range(1, 32))
    all_weekdays = set(range(7))
    day_restricted = days != all_days
    weekday_restricted = weekdays != all_weekdays
    day = after.date()
    for _ in range(366 * 8):
        day_matches = day.day in days
        weekday_matches = day.isoweekday() % 7 in weekdays
        date_matches = (
            day_matches or weekday_matches
            if day_restricted and weekday_restricted
            else day_matches and weekday_matches
        )
        if day.month in months and date_matches:
            for hour in sorted(hours):
                for minute in sorted(minutes):
                    candidate = datetime.combine(
                        day, datetime.min.time(), tzinfo=zone
                    ).replace(hour=hour, minute=minute)
                    if candidate > after:
                        return int(candidate.timestamp()) * 1_000_000_000
        day += timedelta(days=1)
    return None


class NativeScheduleAudit:
    """Record schedule lifecycle without cancelling or synthesizing a wakeup.

    The Claude CLI owns timer storage, firing and native prompt injection. This
    observer only preserves the request, its CLI acknowledgement and every
    subsequent init/task-notification so a cancellation cannot later be
    mistaken for a scheduler loss.
    """

    TOOL_NAMES = {"CronCreate", "CronDelete", "CronList", "ScheduleWakeup"}

    def __init__(
        self,
        path: Path,
        session_id: str,
        *,
        timezone="UTC",
    ):
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("native schedule audit requires a session identity")
        self.path = path
        self.session_id = session_id
        self.timezone = timezone if isinstance(timezone, str) else "UTC"
        self.requests = {}

    def _requested_tool(self, event):
        for block in getattr(event, "content", ()) or ():
            tool_id = getattr(block, "tool_use_id", None)
            if tool_id in self.requests:
                return (
                    tool_id,
                    *self.requests.pop(tool_id),
                    getattr(block, "is_error", False),
                )
        return None

    def _record(self, state: str, **values: Any) -> None:
        row = {
            "state": state,
            "session_id": self.session_id,
            "host_observed_at": datetime.now(UTC).isoformat(),
            **values,
        }
        world_time_ns = row.get("world_time_ns")
        # Native transport timestamps are already absolute World wall time.
        # Adding the World epoch here turns a 2026 deadline into 2083.
        if type(world_time_ns) is int:
            row.setdefault("world_wall_time_ns", world_time_ns)
        row.setdefault("timezone", self.timezone)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as error:
            raise EvidenceFaultError(
                "Native schedule evidence could not be persisted",
                phase="native_schedule_audit",
            ) from error

    def observe(
        self,
        event,
        *,
        world_time_ns=None,
        turn_source=None,
        turn_init_world_time_ns=None,
    ) -> None:
        """Observe one SDK event. Unknown CLI additions remain untouched."""

        event_type = type(event).__name__
        if getattr(event, "session_id", None) not in {None, self.session_id}:
            return
        event_uuid = getattr(event, "uuid", None)
        if event_type == "SystemMessage":
            data = getattr(event, "data", None)
            if isinstance(data, dict):
                if data.get("session_id") not in {None, self.session_id}:
                    return
                if event_uuid is None:
                    event_uuid = data.get("uuid")
        if event_type == "AssistantMessage":
            for block in getattr(event, "content", ()) or ():
                name = getattr(block, "name", None)
                if name not in self.TOOL_NAMES:
                    continue
                tool_id = getattr(block, "id", None)
                tool_input = getattr(block, "input", None)
                self.requests[tool_id] = (name, tool_input)
                self._record(
                    "NATIVE_SCHEDULE_TOOL_REQUEST",
                    tool=name,
                    tool_use_id=tool_id,
                    input=tool_input,
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                )
            return

        if event_type == "UserMessage":
            result = getattr(event, "tool_use_result", None)
            origin = getattr(event, "origin", None)
            if (
                isinstance(origin, dict)
                and origin.get("kind") == "task-notification"
                and origin.get("subkind") == "scheduled-trigger"
            ):
                self._record(
                    "NATIVE_SCHEDULE_TRIGGER_OBSERVED",
                    origin=origin,
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                    # Only native structured metadata may supply these facts.
                    # The pinned CLI can omit them; never infer them from the
                    # prompt, init timing, or a different job's notification.
                    schedule_id=origin.get("taskId"),
                    scheduled_for_world_ns=origin.get("scheduledForNs"),
                    fired_world_ns=origin.get("firedAtNs"),
                    session_injected_world_ns=origin.get("injectedAtNs"),
                )
            request = self._requested_tool(event)
            if request is None:
                return
            tool_use_id, tool, tool_input, failed = request
            if failed:
                self._record(
                    "NATIVE_SCHEDULE_TOOL_FAILED",
                    tool_use_id=tool_use_id,
                    tool=tool,
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                )
                return
            if not isinstance(result, dict):
                self._record(
                    "NATIVE_SCHEDULE_EVIDENCE_INCOMPLETE",
                    tool_use_id=tool_use_id,
                    tool=tool,
                    reason="missing_structured_acknowledgement",
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                )
                return
            if tool == "CronList" and isinstance(result.get("jobs"), list):
                jobs = []
                for job in result["jobs"]:
                    if not isinstance(job, dict):
                        continue
                    value = dict(job)
                    schedule = value.get("cron")
                    world_wall_time_ns = (
                        world_time_ns if type(world_time_ns) is int else None
                    )
                    if isinstance(schedule, str) and world_wall_time_ns is not None:
                        try:
                            value["next_due_world_wall_ns"] = cron_next_occurrence(
                                schedule,
                                world_wall_time_ns,
                                self.timezone,
                            )
                        except (TypeError, ValueError):
                            value["next_due_world_wall_ns"] = None
                    jobs.append(value)
                self._record(
                    "NATIVE_SCHEDULE_LIST",
                    tool_use_id=tool_use_id,
                    tool=tool,
                    jobs=jobs,
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                )
                return
            schedule_id = result.get("id")
            if tool == "CronCreate":
                if not isinstance(schedule_id, str) or not schedule_id:
                    self._record(
                        "NATIVE_SCHEDULE_EVIDENCE_INCOMPLETE",
                        tool_use_id=tool_use_id,
                        tool=tool,
                        reason="missing_schedule_identity",
                        world_time_ns=world_time_ns,
                        native_event_id=event_uuid,
                    )
                    return
                # humanSchedule is presentation text (e.g. "Every day at
                # 9:47 AM"), not a cron expression. The echoed tool-use identity
                # binds the acknowledgement to its original numeric schedule.
                cron = tool_input.get("cron") if isinstance(tool_input, dict) else None
                world_wall_time_ns = (
                    world_time_ns if type(world_time_ns) is int else None
                )
                try:
                    next_due_world_wall_ns = (
                        cron_next_occurrence(
                            cron,
                            world_wall_time_ns,
                            self.timezone,
                        )
                        if world_wall_time_ns is not None
                        else None
                    )
                except (AttributeError, TypeError, ValueError):
                    next_due_world_wall_ns = None
                self._record(
                    "NATIVE_SCHEDULE_CONFIRMED",
                    tool_use_id=tool_use_id,
                    tool=tool,
                    schedule_id=schedule_id,
                    cron=cron,
                    human_schedule=result.get("humanSchedule"),
                    cron_source="tool_request",
                    recurring=result.get("recurring"),
                    durable=result.get("durable"),
                    next_due_world_wall_ns=next_due_world_wall_ns,
                    timezone=self.timezone,
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                )
            elif tool == "CronDelete":
                requested_id = (
                    tool_input.get("id") if isinstance(tool_input, dict) else None
                )
                if result.get("deleted") is False:
                    self._record(
                        "NATIVE_SCHEDULE_TOOL_FAILED",
                        tool_use_id=tool_use_id,
                        tool=tool,
                        world_time_ns=world_time_ns,
                        native_event_id=event_uuid,
                    )
                    return
                if schedule_id is None:
                    schedule_id = requested_id
                if (
                    not isinstance(schedule_id, str)
                    or not schedule_id
                    or requested_id not in {None, schedule_id}
                ):
                    raise EvidenceFaultError(
                        "native schedule deletion has no matching identity",
                        phase="native_schedule_audit",
                    )
                self._record(
                    "NATIVE_SCHEDULE_DELETE_CONFIRMED",
                    tool_use_id=tool_use_id,
                    tool=tool,
                    schedule_id=schedule_id,
                    world_time_ns=world_time_ns,
                    native_event_id=event_uuid,
                )
            return

        if event_type == "ResultMessage":
            origin = getattr(event, "origin", None)
            extra = {}
            if isinstance(turn_source, str) and turn_source:
                extra["turn_source"] = turn_source
            if type(turn_init_world_time_ns) is int:
                extra["turn_init_world_time_ns"] = turn_init_world_time_ns
            self._record(
                "NATIVE_NON_HUMAN_RESULT"
                if isinstance(origin, dict) and origin.get("kind") != "human"
                else "NATIVE_RESULT_OBSERVED",
                origin=origin,
                result_id=getattr(event, "uuid", None),
                world_time_ns=world_time_ns,
                native_event_id=event_uuid,
                **extra,
            )
            return

        if event_type == "SystemMessage" and getattr(event, "subtype", None) == "init":
            self._record(
                "NATIVE_CLI_INIT",
                world_time_ns=world_time_ns,
                native_event_id=event_uuid,
            )
