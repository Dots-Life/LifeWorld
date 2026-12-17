"""Replay native schedule evidence; an init is never a job's firing receipt."""

from __future__ import annotations

from copy import deepcopy
from collections import OrderedDict
from datetime import datetime, UTC
from pathlib import Path
import json
import threading

from harbor.models.trial.outcome import EvidenceFaultError
from harbor_cua.native_schedule_audit import cron_next_occurrence


def timestamp(value):
    return type(value) is int and 0 <= value < 2**63


class NativeScheduleObserver:
    """Incremental, controller-only observer shared by health and idle logging.

    Missing native identities/timestamps stay unknown. No prompt parsing,
    inferred success, timer replacement, or session input is performed here.
    """

    def __init__(self, source: Path, output: Path):
        self.source, self.output = source, output
        self.lock = threading.RLock()
        self.offset = 0
        self.file_identity = None
        self.session_id = None
        self.events = 0
        self.cli_inits = 0
        self.jobs = {}
        self.receipts = {}
        self.missing_future_jobs = {}
        self.unconfirmed = OrderedDict()
        self.unattributed = 0
        self.incomplete_evidence = 0
        self.unmatched = {}
        self.observed_events = {}
        self.latest_world_ns = None
        self.failure = None
        self._records = []
        self._more = False

    def _record(self, state, **fields):
        self._records.append(
            {
                "state": state,
                "session_id": self.session_id,
                "host_observed_at": datetime.now(UTC).isoformat(),
                **fields,
            }
        )

    def _job(self, row, *, listed=False):
        identity = row.get("id") if listed else row.get("schedule_id")
        if not isinstance(identity, str) or not identity:
            self.incomplete_evidence += 1
            self._record(
                "NATIVE_SCHEDULE_PLAN_UNAVAILABLE", reason="missing_schedule_identity"
            )
            return
        value = {
            "schedule_id": identity,
            "cron": row.get("cron"),
            "recurring": row.get("recurring"),
            "durable": row.get("durable"),
            "timezone": row.get("timezone", "UTC"),
            "next_due_world_wall_ns": row.get("next_due_world_wall_ns"),
            "first_due_world_wall_ns": row.get("next_due_world_wall_ns"),
            "cancelled": False,
            "unconfirmed_count": 0,
            "last_examined_due_world_ns": None,
        }
        previous = self.jobs.get(identity)
        if previous is not None:
            # A list reports the next native plan, not proof of earlier fires.
            # Never reset an unverified occurrence merely because it is past.
            if previous["cron"] != value["cron"]:
                raise ValueError("native schedule identity changed its cron")
            if not listed and previous["cancelled"]:
                raise ValueError("cancelled native schedule identity was reused")
            return
        self.jobs[identity] = value
        if not timestamp(value["next_due_world_wall_ns"]):
            self._record(
                "NATIVE_SCHEDULE_PLAN_UNAVAILABLE",
                schedule_id=identity,
                reason="missing_due_time",
            )

    def _trigger(self, row, *, reconsider=False):
        event_id = row.get("native_event_id")
        if not isinstance(event_id, str) or not event_id:
            self.unattributed += 1
            self._record(
                "NATIVE_SCHEDULE_TRIGGER_UNCORRELATED",
                reason="missing_native_event_identity",
            )
            return
        signature = {
            key: row.get(key)
            for key in (
                "schedule_id",
                "scheduled_for_world_ns",
                "origin",
                "fired_world_ns",
                "session_injected_world_ns",
            )
        }
        if event_id in self.observed_events:
            if self.observed_events[event_id] != signature:
                raise ValueError(
                    "native trigger identity was reused with different evidence"
                )
            if not reconsider:
                return
        self.observed_events[event_id] = signature
        identity = row.get("schedule_id")
        job = self.jobs.get(identity)
        due = row.get("scheduled_for_world_ns")
        for name in (
            "scheduled_for_world_ns",
            "fired_world_ns",
            "session_injected_world_ns",
        ):
            if row.get(name) is not None and not timestamp(row[name]):
                raise ValueError("native trigger has an invalid timestamp")
        # An id alone does not prove which occurrence fired (a native manual
        # force-run can also name a one-shot). Require the occurrence receipt.
        if job is None or not timestamp(due):
            if reconsider:
                return
            self.unattributed += 1
            self.unmatched[event_id] = row
            self._record(
                "NATIVE_SCHEDULE_TRIGGER_UNCORRELATED",
                schedule_id=identity,
                native_event_id=event_id,
                reason="missing_schedule_identity"
                if job is None
                else "missing_occurrence_identity",
                native_observed_world_ns=row.get("world_time_ns"),
                scheduled_for_world_ns=due,
                fired_world_ns=row.get("fired_world_ns"),
                session_injected_world_ns=row.get("session_injected_world_ns"),
            )
            return
        if self.unmatched.pop(event_id, None) is not None:
            self.unattributed -= 1
        key = identity, due
        duplicate = key in self.receipts
        examined = job["last_examined_due_world_ns"]
        first = job["first_due_world_wall_ns"]
        late = (
            not duplicate
            and timestamp(examined)
            and timestamp(first)
            and first <= due <= examined
            and cron_next_occurrence(job["cron"], due - 1, job["timezone"]) == due
        )
        if late:
            job["unconfirmed_count"] = max(0, job["unconfirmed_count"] - 1)
        self.receipts[key] = row
        self._resolve_missing(identity, "native_trigger", row.get("world_time_ns"))
        self.unconfirmed.pop(key, None)
        self._record(
            "NATIVE_SCHEDULE_DUPLICATE_TRIGGER"
            if duplicate
            else "NATIVE_SCHEDULE_LATE_CONFIRMED"
            if late
            else "NATIVE_SCHEDULE_INPUT_OBSERVED",
            schedule_id=identity,
            scheduled_for_world_ns=due,
            native_event_id=event_id,
            fired_world_ns=row.get("fired_world_ns"),
            native_observed_world_ns=row.get("world_time_ns"),
            session_injected_world_ns=row.get("session_injected_world_ns"),
            source_host_observed_at=row["host_observed_at"],
            cancelled=job["cancelled"],
            trigger_drift_ns=row["fired_world_ns"] - due
            if timestamp(row.get("fired_world_ns"))
            else None,
            plan_observed_after_trigger=reconsider,
        )
        if job["recurring"] is False:
            # The native receipt is authoritative even when CLI creation/ack
            # crossed a cron boundary. Preserve the computed plan separately.
            if job["first_due_world_wall_ns"] != due:
                self._record(
                    "NATIVE_SCHEDULE_PLAN_DRIFT",
                    schedule_id=identity,
                    computed_due_world_ns=job["first_due_world_wall_ns"],
                    scheduled_for_world_ns=due,
                    native_event_id=event_id,
                )
            job["next_due_world_wall_ns"] = None

    def _resolve_missing(self, identity, reason, observed):
        if self.missing_future_jobs.pop(identity, None) is not None:
            self._record(
                "NATIVE_SCHEDULE_LIST_ABSENCE_RESOLVED",
                schedule_id=identity,
                reason=reason,
                native_observed_world_ns=observed,
            )

    def _reconcile_list(self, row):
        listed = {job.get("id") for job in row["jobs"]}
        observed = row.get("world_time_ns")
        for identity in listed:
            self._resolve_missing(identity, "listed_again", observed)
        if not timestamp(observed):
            return
        for identity, job in self.jobs.items():
            due = job["next_due_world_wall_ns"]
            if identity in listed or job["cancelled"] or not timestamp(due):
                continue
            if job["recurring"] is False and due <= observed + 90_000_000_000:
                # Claude Code auto-deletes one-shot jobs once they fire; absence
                # from an authoritative CronList at/after the firing window
                # confirms the one-shot plan is consumed.
                key = identity, due
                if key not in self.receipts:
                    self.receipts[key] = row
                self._resolve_missing(identity, "native_list_consumed", observed)
                self.unconfirmed.pop(key, None)
                job["last_examined_due_world_ns"] = due
                job["next_due_world_wall_ns"] = None
                self._record(
                    "NATIVE_SCHEDULE_CONSUMED_BY_LIST",
                    schedule_id=identity,
                    scheduled_for_world_ns=due,
                    native_observed_world_ns=observed,
                    list_native_event_id=row.get("native_event_id"),
                )
                continue
            if (
                identity in self.missing_future_jobs
                or job["durable"] is not True
                or job["recurring"] is not False
            ):
                continue
            value = {
                "schedule_id": identity,
                "scheduled_for_world_ns": due,
                "native_observed_world_ns": observed,
                "list_native_event_id": row.get("native_event_id"),
            }
            self.missing_future_jobs[identity] = value
            # This is an observed absence, not proof of lost delivery. Keep
            # the plan until an explicit trigger/delete/list resolves it.
            self._record("NATIVE_SCHEDULE_MISSING_FROM_LIST", **value)

    def _consume_native_session_turn(self, row):
        if row.get("turn_source") != "native_session":
            return
        init_ns = row.get("turn_init_world_time_ns")
        if not timestamp(init_ns):
            return
        candidates = []
        for identity, job in self.jobs.items():
            if job["cancelled"]:
                continue
            grace = (
                60_000_000_000
                if job["recurring"] is False
                else 1860_000_000_000
            )
            seen_dues = set()
            due = job["next_due_world_wall_ns"]
            if (
                timestamp(due)
                and (identity, due) not in self.receipts
                and due - 90_000_000_000 <= init_ns <= due + grace
            ):
                candidates.append((identity, job, due, False))
                seen_dues.add(due)
            for (u_id, u_due) in self.unconfirmed:
                if (
                    u_id == identity
                    and u_due not in seen_dues
                    and (identity, u_due) not in self.receipts
                    and u_due - 90_000_000_000 <= init_ns <= u_due + grace
                ):
                    candidates.append((identity, job, u_due, True))
                    seen_dues.add(u_due)
        # Only consume when the autonomous native-session turn maps uniquely to
        # one scheduled occurrence; overlapping due windows stay unconfirmed.
        if len(candidates) != 1:
            return
        identity, job, due, late = candidates[0]
        key = identity, due
        if late:
            job["unconfirmed_count"] = max(0, job["unconfirmed_count"] - 1)
        self.receipts[key] = row
        self._resolve_missing(identity, "native_session_turn", row.get("world_time_ns"))
        self.unconfirmed.pop(key, None)
        self._record(
            "NATIVE_SCHEDULE_LATE_CONFIRMED"
            if late
            else "NATIVE_SCHEDULE_INPUT_OBSERVED",
            schedule_id=identity,
            scheduled_for_world_ns=due,
            native_event_id=row.get("native_event_id"),
            result_id=row.get("result_id"),
            evidence_source="native_session_turn",
            fired_world_ns=init_ns,
            native_observed_world_ns=row.get("world_time_ns"),
            session_injected_world_ns=init_ns,
            source_host_observed_at=row["host_observed_at"],
            cancelled=job["cancelled"],
            trigger_drift_ns=init_ns - due,
            plan_observed_after_trigger=False,
        )
        if not late:
            job["last_examined_due_world_ns"] = due
            job["next_due_world_wall_ns"] = (
                cron_next_occurrence(job["cron"], due, job["timezone"])
                if job["recurring"] is True
                else None
            )

    def _apply(self, row):
        if not isinstance(row, dict):
            raise ValueError("native audit record is not an object")
        identity = row.get("session_id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("native audit omitted its session identity")
        if self.session_id not in {None, identity}:
            raise ValueError("native audit changed its session identity")
        self.session_id = identity
        observed = row.get("host_observed_at")
        if (
            not isinstance(observed, str)
            or datetime.fromisoformat(observed).tzinfo is None
        ):
            raise ValueError("native audit omitted its host observation time")
        self.events += 1
        if timestamp(row.get("world_time_ns")):
            self.latest_world_ns = max(self.latest_world_ns or 0, row["world_time_ns"])
        state = row.get("state")
        if state == "NATIVE_SCHEDULE_CONFIRMED":
            self._job(row)
        elif state == "NATIVE_SCHEDULE_LIST":
            for job in row["jobs"]:
                self._job({**job, "timezone": row["timezone"]}, listed=True)
            self._reconcile_list(row)
        elif state == "NATIVE_SCHEDULE_DELETE_CONFIRMED":
            self._resolve_missing(
                row["schedule_id"], "native_delete", row.get("world_time_ns")
            )
            job = self.jobs.get(row["schedule_id"])
            retired = 0
            if job is not None:
                job["cancelled"] = True
                retired = job["unconfirmed_count"]
                job["unconfirmed_count"] = 0
            # A proven cancellation retires future observation obligations.
            self.unconfirmed = OrderedDict(
                (key, value)
                for key, value in self.unconfirmed.items()
                if key[0] != row["schedule_id"]
            )
            self._record(
                "NATIVE_SCHEDULE_CANCELLED",
                schedule_id=row["schedule_id"],
                native_observed_world_ns=row.get("world_time_ns"),
                retired_unconfirmed_count=retired,
            )
        elif state == "NATIVE_CLI_INIT":
            self.cli_inits += 1
        elif state == "NATIVE_SCHEDULE_TRIGGER_OBSERVED":
            self._trigger(row)
        elif state == "NATIVE_SCHEDULE_EVIDENCE_INCOMPLETE":
            self.incomplete_evidence += 1
        elif state == "NATIVE_RESULT_OBSERVED":
            self._consume_native_session_turn(row)
        elif state not in {
            "NATIVE_SCHEDULE_TOOL_REQUEST",
            "NATIVE_SCHEDULE_TOOL_FAILED",
            "NATIVE_NON_HUMAN_RESULT",
        }:
            raise ValueError("unsupported native schedule evidence state")

    def _read(self):
        try:
            with self.source.open("rb") as stream:
                import os

                info = os.fstat(stream.fileno())
                identity = info.st_dev, info.st_ino
                if self.file_identity is not None and (
                    identity != self.file_identity or info.st_size < self.offset
                ):
                    raise ValueError(
                        "native schedule journal was replaced or truncated"
                    )
                self.file_identity = identity
                stream.seek(self.offset)
                data = stream.read(1024 * 1024)
        except FileNotFoundError:
            if self.file_identity is not None:
                raise ValueError("native schedule journal disappeared") from None
            return
        end = data.rfind(b"\n") + 1
        if not end and len(data) == 1024 * 1024:
            raise ValueError("native schedule record exceeded its evidence limit")
        for line in data[:end].splitlines():
            self._apply(json.loads(line))
        self.offset += end
        self._more = info.st_size > self.offset

    def observe(self, world_now_ns, *, final=False):
        with self.lock:
            if self.failure is not None:
                raise self.failure
            try:
                self._records = []
                self._read()
                if final:
                    for _ in range(64):
                        if not self._more:
                            break
                        before = self.offset
                        self._read()
                        if self.offset == before:
                            raise ValueError(
                                "native schedule journal ends in a partial record"
                            )
                    else:
                        raise ValueError(
                            "native schedule journal exceeded its final read budget"
                        )
                if timestamp(world_now_ns):
                    self.latest_world_ns = max(self.latest_world_ns or 0, world_now_ns)
                for row in tuple(self.unmatched.values()):
                    self._trigger(row, reconsider=True)
                world_now_ns = self.latest_world_ns
                backlog = self._more
                if timestamp(world_now_ns):
                    for job in self.jobs.values():
                        if job["cancelled"]:
                            continue
                        for _ in range(64):
                            due = job["next_due_world_wall_ns"]
                            if not timestamp(due):
                                break
                            key = job["schedule_id"], due
                            grace = (
                                60_000_000_000
                                if job["recurring"] is False
                                else 1860_000_000_000
                            )
                            if key not in self.receipts and world_now_ns <= due + grace:
                                break
                            if key not in self.receipts:
                                value = {
                                    **job,
                                    "evidence_status": "unconfirmed",
                                    "observed_world_wall_ns": world_now_ns,
                                }
                                self.unconfirmed[key] = value
                                job["unconfirmed_count"] += 1
                                if len(self.unconfirmed) > 64:
                                    self.unconfirmed.popitem(last=False)
                                self._record(
                                    "NATIVE_SCHEDULE_UNCONFIRMED",
                                    **value,
                                    scheduled_for_world_ns=due,
                                    fired_world_ns=None,
                                    session_injected_world_ns=None,
                                )
                            job["last_examined_due_world_ns"] = due
                            job["next_due_world_wall_ns"] = (
                                cron_next_occurrence(job["cron"], due, job["timezone"])
                                if job["recurring"] is True
                                else None
                            )
                        else:
                            backlog = True
                unconfirmed_count = sum(
                    job["unconfirmed_count"] for job in self.jobs.values()
                )
                incomplete = self.incomplete_evidence + sum(
                    not timestamp(job["first_due_world_wall_ns"])
                    or type(job["recurring"]) is not bool
                    for job in self.jobs.values()
                    if not job["cancelled"]
                )
                snapshot = {
                    "events": self.events,
                    "cli_inits": self.cli_inits,
                    "active": deepcopy(
                        [job for job in self.jobs.values() if not job["cancelled"]]
                    ),
                    "overdue": deepcopy(list(self.unconfirmed.values())[-64:]),
                    "unconfirmed_count": unconfirmed_count if self.session_id else None,
                    "missing_future_jobs": deepcopy(
                        list(self.missing_future_jobs.values())
                    ),
                    "incomplete_plans": incomplete if self.session_id else None,
                    "unattributed_triggers": self.unattributed
                    if self.session_id
                    else None,
                    # This observer covers native schedule events only, never
                    # arbitrary shell programs or product activity. Silence is
                    # not a firing failure and unavailable evidence is not zero.
                    "coverage_scope": "native_schedule_events",
                    "audit_backlog": backlog,
                    "coverage": "not_observed"
                    if not self.session_id
                    else "partial"
                    if incomplete or self.unattributed
                    else "native_schedule_events",
                }
                if final:
                    self._record(
                        "NATIVE_SCHEDULE_AUDIT_FINAL"
                        if self.session_id
                        else "NATIVE_SCHEDULE_AUDIT_UNAVAILABLE",
                        world_time_ns=world_now_ns,
                        unconfirmed_count=snapshot["unconfirmed_count"],
                        unattributed_triggers=snapshot["unattributed_triggers"],
                        incomplete_plans=snapshot["incomplete_plans"],
                        coverage=snapshot["coverage"],
                        coverage_scope=snapshot["coverage_scope"],
                        audit_backlog=backlog,
                    )
                if self._records:
                    import os

                    self.output.parent.mkdir(parents=True, exist_ok=True)
                    with self.output.open("a", encoding="utf-8") as stream:
                        stream.write(
                            "".join(
                                json.dumps(row, ensure_ascii=False) + "\n"
                                for row in self._records
                            )
                        )
                        stream.flush()
                        os.fsync(stream.fileno())
                return snapshot
            except (OSError, ValueError, TypeError, KeyError, UnicodeError) as error:
                self.failure = EvidenceFaultError(
                    "Native schedule audit is invalid: " + type(error).__name__,
                    phase="native_schedule_audit",
                )
                raise self.failure from error
