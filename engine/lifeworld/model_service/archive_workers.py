"""Independent bounded publishers for sealed Trial, model and activity evidence."""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import datetime
import os
import threading
import time


# A row whose archive raised backs off exponentially (10 min .. 2 h) instead of
# retrying every interval at the head of the oldest-first queue.
FAILURE_BACKOFF_SEC = 600.0
FAILURE_BACKOFF_MAX_SEC = 7200.0
# v3.6 I-5: a full catalog scan of a 3.8 GB database took ~6.7 s and used ~67%
# of the archive process CPU when the trials lane re-read it every second.
# Lanes share one scan; a scan is reused for at most max(interval, factor x its
# own duration), so an expensive scan can never run back to back.
SCAN_COST_FACTOR = 3.0


class SharedScan:
    """One catalog scan shared by every archive lane, bounded by its own cost."""

    def __init__(self, read, *, interval, clock=time.monotonic):
        self.read = read
        self.interval = interval
        self.clock = clock
        self.lock = threading.Lock()
        self.rows = None
        self.read_at = float("-inf")
        self.cost = 0.0
        self.scans = 0

    def spacing(self, minimum):
        return max(minimum, SCAN_COST_FACTOR * self.cost)

    def get(self, minimum):
        """Rows from a scan no older than ``spacing(minimum)``."""
        with self.lock:
            now = self.clock()
            if self.rows is not None and now - self.read_at < self.spacing(minimum):
                return list(self.rows)
            started = self.clock()
            rows = list(self.read())
            self.cost = self.clock() - started
            self.rows, self.read_at = rows, self.clock()
            self.scans += 1
            return list(rows)


def _epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _percentiles(records):
    """p50/p95 seconds from Trial end to archive commit."""
    waits = sorted(
        r["committed_at"] - end
        for r in records
        if (end := _epoch(r.get("finished_at"))) is not None
        and isinstance(r.get("committed_at"), (int, float))
    )
    if not waits:
        return {"count": 0, "p50_sec": None, "p95_sec": None}
    pick = lambda q: round(waits[min(len(waits) - 1, int(q * (len(waits) - 1) + 0.5))], 1)
    return {"count": len(waits), "p50_sec": pick(0.5), "p95_sec": pick(0.95)}


class ArchiveWorkers:
    def __init__(
        self, root, archive, stopped, *, workers=4, interval=10, trial_workers=None
    ):
        if workers < 1 or workers > 16 or interval <= 0:
            raise ValueError("invalid archive worker limits")
        if trial_workers is None:
            trial_workers = int(os.environ.get("LIFEWORLD_TRIAL_ARCHIVE_WORKERS", "12"))
        if trial_workers < 1 or trial_workers > 16:
            raise ValueError("invalid trial archive worker limit")
        self.root = root
        self.archive = archive
        self.stopped = stopped
        self.workers = workers
        self.trial_workers = trial_workers
        self.interval = interval
        self._scan = None  # SharedScan over archive_ready_rows(), created lazily
        self._job_failed = set()
        self.lock = threading.Lock()
        self.threads = []
        self.timings = deque(maxlen=512)
        self.lanes = {
            name: {
                "pass_started_at": None,
                "pass_completed_at": None,
                "last_progress_at": None,
                "completed": 0,
                "active": {},
                "errors": [],
            }
            for name in (
                "trials",
                "reclaim",
                "models",
                "maintenance",
                "checkpoints",
                "exports",
            )
        }

    def snapshot(self):
        with self.lock:
            lanes = deepcopy(self.lanes)
            timings = list(self.timings)
        lanes["trials"]["finish_to_commit"] = _percentiles(timings)
        return lanes

    def record_timing(self, record):
        with self.lock:
            self.timings.append(record)

    def _failed_last(self, lane, identity):
        """True when this identity's most recent job in lane raised."""
        with self.lock:
            return (lane, identity) in self._job_failed

    def _run_job(self, lane, identity, operation):
        with self.lock:
            self._job_failed.discard((lane, identity))
            self.lanes[lane]["active"][identity] = {"started_at": time.time()}
        changed = False
        try:
            result = operation()
            changed = result.get("changed") if isinstance(result, dict) else result
            with self.lock:
                self.lanes[lane]["completed"] += int(bool(changed))
                self.lanes[lane]["last_progress_at"] = time.time()
                if isinstance(result, dict):
                    self.lanes[lane]["last_cut"] = result
        except BlockingIOError:
            # A current producer still owns this scope; retry the next pass.
            pass
        except Exception as error:
            with self.lock:
                self._job_failed.add((lane, identity))
                errors = self.lanes[lane]["errors"]
                errors.append(
                    {
                        "owner": identity,
                        "at": time.time(),
                        "error": type(error).__name__ + ": " + str(error)[:512],
                    }
                )
                del errors[:-20]
        finally:
            with self.lock:
                del self.lanes[lane]["active"][identity]
        return changed

    def _batch(self, lane, jobs, *, workers=None):
        # Submit at most workers jobs. A slow copy occupies only its own slot;
        # completed jobs release slots immediately instead of gating a batch.
        iterator = iter(jobs)
        pending = set()
        exhausted = False
        limit = workers or self.workers
        with ThreadPoolExecutor(
            max_workers=limit, thread_name_prefix="archive-" + lane
        ) as pool:
            while not self.stopped.is_set() and (pending or not exhausted):
                while not exhausted and len(pending) < limit:
                    try:
                        identity, operation = next(iterator)
                    except StopIteration:
                        exhausted = True
                        break
                    pending.add(pool.submit(self._run_job, lane, identity, operation))
                if pending:
                    done, pending = wait(
                        pending, timeout=1, return_when=FIRST_COMPLETED
                    )
                    for future in done:
                        future.result()

    def _ready(self, lane, minimum):
        """Lane rows from the shared catalog scan (pending first, oldest ending)."""
        from harbor.content_development import trial_archive

        with self.lock:
            if self._scan is None:
                self._scan = SharedScan(trial_archive.archive_ready_rows, interval=self.interval)
        rows = self._scan.get(minimum)
        if lane == "pending":
            return [r for r in rows if r.get("artifact_archive_status") != "committed"]
        if lane == "committed":
            return [r for r in rows if r.get("artifact_archive_status") == "committed"]
        return rows

    def _trials(self):
        from harbor.content_development import trial_archive

        database, local, cold = trial_archive.archive_locations()
        trial_archive.timing_sink = self.record_timing
        self._continuous(
            "trials",
            lambda: self._ready("pending", min(1.0, self.interval)),
            lambda row: trial_archive.archive_trial(database, row, local, cold),
            self.trial_workers,
            spacing=lambda minimum: self._scan.spacing(minimum) if self._scan else minimum,
        )

    def _reclaim(self):
        from harbor.content_development import trial_archive

        # Committed rows only finish local reclamation: never ahead of an
        # unarchived ending, and with a single slot.
        database, local, cold = trial_archive.archive_locations()
        self._batch(
            "reclaim",
            (
                (row["id"], lambda row=row: trial_archive.archive_trial(database, row, local, cold))
                for row in self._ready("committed", self.interval)
            ),
            workers=1,
        )

    def _continuous(self, lane, read, publish, limit, *, spacing=None):
        """Refill every free slot from a fresh catalog read (oldest ending first).

        A pass snapshot made a new ending wait for every Trial already listed
        (R193c: 6-7 h finish->archive under a 290-ending burst). Rows that
        declined (not yet handed over, lock held) are not retried until the
        catalog is re-read after ``interval``; failures surface in lane errors.
        ``spacing(minimum)`` widens the re-read interval by the scan's own cost.
        """
        spacing = spacing or (lambda minimum: minimum)
        pending = {}
        deferred = {}
        # Consecutive failures per row: a failing row backs off exponentially
        # (from FAILURE_BACKOFF_SEC) so it never re-takes the oldest-first queue
        # head every interval and starves every row behind it (R195).
        failures = {}
        reread = min(1.0, self.interval)
        with ThreadPoolExecutor(
            max_workers=limit, thread_name_prefix="archive-" + lane
        ) as pool:
            rows, read_at = [], float("-inf")
            while not self.stopped.is_set():
                now = time.monotonic()
                if len(pending) < limit and (
                    now - read_at >= spacing(reread if not rows else self.interval)
                ):
                    deferred = {k: v for k, v in deferred.items() if v > now}
                    rows = [
                        r for r in read()
                        if r["id"] not in pending and r["id"] not in deferred
                    ]
                    read_at = now
                while rows and len(pending) < limit:
                    row = rows.pop(0)
                    if row["id"] in pending or row["id"] in deferred:
                        continue
                    pending[row["id"]] = pool.submit(
                        self._run_job, lane, row["id"], lambda row=row: publish(row)
                    )
                if not pending:
                    if self.stopped.wait(reread):
                        break
                    continue
                done, _ = wait(set(pending.values()), timeout=1, return_when=FIRST_COMPLETED)
                for identity in [k for k, f in pending.items() if f in done]:
                    changed = pending.pop(identity).result()
                    if changed:
                        failures.pop(identity, None)
                    elif self._failed_last(lane, identity):
                        count = failures[identity] = failures.get(identity, 0) + 1
                        deferred[identity] = time.monotonic() + min(
                            FAILURE_BACKOFF_MAX_SEC,
                            FAILURE_BACKOFF_SEC * 2 ** (count - 1),
                        )
                    else:
                        deferred[identity] = time.monotonic() + self.interval
                if done and time.monotonic() - read_at >= spacing(reread):
                    rows = []  # stale list: a freed slot takes the oldest ending
            for future in pending.values():
                future.result()

    def _models(self):
        from .archive import archive_trial_models

        # Model segments are immutable and have their own snapshot/commit
        # protocol. Neither SFT processing nor copying all Trial files is a
        # prerequisite for publishing these terminal scopes.
        trials = [row["id"] for row in self._ready(None, self.interval)]
        gateways = [
            self.root,
            *(
                p
                for p in self.root.parent.glob("lifeworld.*")
                if p != self.root and not (p / "dump").is_symlink()
            ),
        ]
        self._batch(
            "models",
            (
                (
                    gateway.name + "/" + trial,
                    lambda gateway=gateway, trial=trial: archive_trial_models(
                        gateway, self.archive, trial
                    ),
                )
                for gateway in gateways
                for trial in trials
            ),
        )

    def _maintenance(self):
        from harbor.content_development.trial_archive import maintain_archive_storage

        errors = []
        maintain_archive_storage(errors=errors)
        with self.lock:
            self.lanes["maintenance"]["errors"] = errors[-20:]

    def _exports(self):
        from harbor.content_development.model_evidence_retry import (
            pending_exports,
            retry_export,
        )
        from harbor.content_development.trial_archive import archive_locations

        database, local, _ = archive_locations()
        self._batch(
            "exports",
            (
                (row["id"], lambda row=row: retry_export(database, row, local))
                for row in pending_exports(database, local)
            ),
            workers=1,
        )

    def _checkpoints(self):
        from harbor.content_development.running_checkpoint import pending_rows
        from harbor.content_development.trial_archive import archive_locations
        from .checkpoint import participant_index, publish_running_trial

        database, local, cold = archive_locations()
        gateways = [
            self.root,
            *(
                p
                for p in self.root.parent.glob("lifeworld.*")
                if p != self.root and not (p / "dump").is_symlink()
            ),
        ]
        participants, errors = participant_index(gateways)
        with self.lock:
            self.lanes["checkpoints"]["errors"] = errors[-20:]
        self._batch(
            "checkpoints",
            (
                (
                    row["id"],
                    lambda row=row: publish_running_trial(
                        row,
                        local,
                        cold,
                        gateways,
                        participants=participants.get(row["id"], []),
                    ),
                )
                for row in pending_rows(database, local)
            ),
            workers=self.workers,
        )

    def _loop(self, lane, operation):
        while not self.stopped.is_set():
            with self.lock:
                self.lanes[lane]["pass_started_at"] = time.time()
                self.lanes[lane]["errors"] = []
            self._run_job(lane, "scan", operation)
            with self.lock:
                self.lanes[lane]["pass_completed_at"] = time.time()
            self.stopped.wait(self.interval)

    def start(self):
        if self.threads:
            raise RuntimeError("archive publishers already started")
        for lane, operation in (
            ("trials", self._trials),
            ("reclaim", self._reclaim),
            ("models", self._models),
            ("maintenance", self._maintenance),
            ("checkpoints", self._checkpoints),
            ("exports", self._exports),
        ):
            thread = threading.Thread(
                target=self._loop,
                args=(lane, operation),
                name="archive-" + lane,
                daemon=True,
            )
            self.threads.append(thread)
            thread.start()
