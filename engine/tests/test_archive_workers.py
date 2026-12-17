"""Slow shared I/O must not prevent unrelated terminal evidence publication."""

import json
import sqlite3
import threading
import time

from lifeworld.model_service.archive_workers import ArchiveWorkers


def test_blocked_trial_and_activity_do_not_gate_model_or_other_trials(
    tmp_path, monkeypatch
):
    from harbor.content_development import trial_archive
    from lifeworld.model_service import archive

    local, cold = tmp_path / "local", tmp_path / "cold"
    database = tmp_path / "catalog.sqlite3"
    root = tmp_path / "gateways/platform"
    root.mkdir(parents=True)
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records(kind TEXT,id TEXT,payload TEXT)")
        for index in range(330):
            name = f"trial-{index:03}"
            path = local / name
            path.mkdir(parents=True)
            (path / "result.json").write_text(json.dumps({"trial": name}))
            row = {"id": name, "state": "completed", "trial_dir": str(path)}
            db.execute(
                "INSERT INTO records VALUES(?,?,?)", ("preview", name, json.dumps(row))
            )
    monkeypatch.setenv("LIFEWORLD_TRIAL_SPOOL_ROOT", str(local))
    monkeypatch.setenv("LIFEWORLD_TRIAL_ARCHIVE_DIR", str(cold))
    monkeypatch.setenv("LIFEWORLD_ARCHIVE_DATABASE", str(database))
    monkeypatch.delenv("LIFEWORLD_SFT_POSTPROCESS_CONFIG", raising=False)
    blocked, release, models = threading.Event(), threading.Event(), threading.Event()
    original = trial_archive.archive_trial

    def publish(database, row, local, cold):
        if row["id"] == "trial-000":
            blocked.set()
            assert release.wait(90)
        return original(database, row, local, cold)

    def maintenance(**kwargs):
        assert release.wait(90)

    def model_archive(root, archive, trial):
        models.set()
        return True

    monkeypatch.setattr(trial_archive, "archive_trial", publish)
    monkeypatch.setattr(trial_archive, "maintain_archive_storage", maintenance)
    monkeypatch.setattr(archive, "archive_trial_models", model_archive)
    stopped = threading.Event()
    workers = ArchiveWorkers(root, tmp_path / "models", stopped, workers=4, interval=30)
    workers.start()
    try:
        assert blocked.wait(5)
        assert models.wait(5), "model evidence waited for Trial/activity archives"
        deadline = time.monotonic() + 60  # shared CPFS tmp is slow; trial-000 stays blocked throughout
        while time.monotonic() < deadline:
            with sqlite3.connect(database) as db:
                committed = db.execute(
                    "SELECT count(*) FROM records WHERE json_extract(payload,'$.artifact_archive_status')='committed'"
                ).fetchone()[0]
            if committed == 329:
                break
            time.sleep(0.02)
        assert committed == 329, "one blocked copy held unrelated terminal Trials"
        assert (local / "trial-000/result.json").is_file()
        assert not (cold / "trial-000/archive-manifest.json").exists()
        status = workers.snapshot()
        assert "trial-000" in status["trials"]["active"]
        assert status["trials"]["last_progress_at"] is not None
        assert status["trials"]["pass_completed_at"] is None
    finally:
        stopped.set()
        release.set()
        for thread in workers.threads:
            thread.join(10)
            assert not thread.is_alive()
    with sqlite3.connect(database) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM records WHERE json_extract(payload,'$.artifact_archive_status')='committed'"
            ).fetchone()[0]
            == 330
        )


def _workers(tmp_path, **kwargs):
    stopped = threading.Event()
    root = tmp_path / "gateways/platform"
    root.mkdir(parents=True, exist_ok=True)
    return ArchiveWorkers(root, tmp_path / "models", stopped, interval=30, **kwargs), stopped


def test_trial_lane_refills_from_fresh_reads_within_bound(tmp_path):
    """A freed slot takes a newly ended Trial without waiting for a pass,
    and the trial lane never exceeds its worker bound."""
    workers, stopped = _workers(tmp_path, trial_workers=3)
    catalog = [{"id": f"t{i}"} for i in range(6)]
    done, lock, peak, active = set(), threading.Lock(), [0], [0]
    late_published = threading.Event()

    def read():
        with lock:
            return [r for r in catalog if r["id"] not in done]

    def publish(row):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
            done.add(row["id"])
            if row["id"] == "t1":
                catalog.append({"id": "late"})  # ends while the lane is busy
        if row["id"] == "late":
            late_published.set()
        return True

    thread = threading.Thread(
        target=workers._continuous, args=("trials", read, publish, 3), daemon=True
    )
    thread.start()
    try:
        assert late_published.wait(10), "new ending waited for a full pass"
        deadline = time.monotonic() + 5
        while len(done) < 7 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(done) == 7
        assert peak[0] <= 3
    finally:
        stopped.set()
        thread.join(10)
    assert workers.snapshot()["trials"]["completed"] == 7


def test_declined_trial_is_deferred_not_hot_looped(tmp_path):
    workers, stopped = _workers(tmp_path, trial_workers=2)
    calls = []

    def publish(row):
        calls.append(row["id"])
        return False  # not handed over yet (e.g. lock held)

    thread = threading.Thread(
        target=workers._continuous,
        args=("trials", lambda: [{"id": "waiting"}], publish, 2),
        daemon=True,
    )
    thread.start()
    time.sleep(1.5)
    stopped.set()
    thread.join(10)
    assert 1 <= len(calls) <= 2


def test_trial_worker_limit_validation_and_percentiles(tmp_path, monkeypatch):
    import pytest

    with pytest.raises(ValueError):
        _workers(tmp_path, trial_workers=17)
    monkeypatch.setenv("LIFEWORLD_TRIAL_ARCHIVE_WORKERS", "12")
    workers, _ = _workers(tmp_path)
    assert workers.trial_workers == 12
    for wait_sec in (60, 120, 600):
        workers.record_timing(
            {"finished_at": 1000.0, "committed_at": 1000.0 + wait_sec}
        )
    stats = workers.snapshot()["trials"]["finish_to_commit"]
    assert stats == {"count": 3, "p50_sec": 120.0, "p95_sec": 600.0}
    assert "reclaim" in workers.snapshot()


def test_failing_rows_at_queue_head_back_off_and_do_not_starve_others(tmp_path, monkeypatch):
    """R195: 24 stub rows at the head of the oldest-first queue raised on every
    pass and refilled every slot each interval, so 209 copyable Trials never
    got one. A raising row must back off and let later rows through."""
    from lifeworld.model_service import archive_workers as module

    monkeypatch.setattr(module, "FAILURE_BACKOFF_SEC", 60.0)
    workers, stopped = _workers(tmp_path, trial_workers=2)
    workers.interval = 0.05  # re-read fast; only the failure backoff may hold rows
    catalog = [{"id": f"stub{i}"} for i in range(4)] + [{"id": f"ok{i}"} for i in range(6)]
    calls, done, lock = [], set(), threading.Lock()

    def read():
        with lock:
            return [r for r in catalog if r["id"] not in done]

    def publish(row):
        with lock:
            calls.append(row["id"])
        if row["id"].startswith("stub"):
            raise FileNotFoundError("stub retry directory")
        with lock:
            done.add(row["id"])
        return True

    thread = threading.Thread(
        target=workers._continuous, args=("trials", read, publish, 2), daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while len(done) < 6 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(done) == 6, "failing head rows starved the copyable ones"
        time.sleep(0.5)  # many re-reads at interval=0.05
    finally:
        stopped.set()
        thread.join(10)
    stub_calls = [c for c in calls if c.startswith("stub")]
    assert len(stub_calls) == 4, f"failing rows retried before their backoff: {stub_calls}"
    assert len(workers.snapshot()["trials"]["errors"]) == 4


def test_expensive_catalog_scan_is_shared_and_never_back_to_back(tmp_path, monkeypatch):
    """v3.6 I-5: one full scan cost ~6.7 s; re-reading it every second used
    most of the archive CPU. Lanes share one scan, and a scan is reused for
    SCAN_COST_FACTOR x its own duration even when slots keep freeing."""
    from harbor.content_development import trial_archive
    from lifeworld.model_service import archive_workers as module

    clock = [0.0]
    scans = []

    def scan():
        scans.append(clock[0])
        clock[0] += 2.0  # each scan "costs" 2 s of wall time on the fake clock
        return [
            {"id": "old", "artifact_archive_status": None},
            {"id": "done", "artifact_archive_status": "committed"},
        ]

    monkeypatch.setattr(trial_archive, "archive_ready_rows", scan)
    workers, _ = _workers(tmp_path)
    workers.interval = 0.5
    workers._scan = module.SharedScan(scan, interval=0.5, clock=lambda: clock[0])
    first = workers._ready("pending", 1.0)
    # Other lanes and a freed slot within 3 x 2 s reuse the same scan.
    clock[0] += 1.0
    assert workers._ready("committed", 0.5) == [{"id": "done", "artifact_archive_status": "committed"}]
    assert workers._ready(None, 0.5)[0]["id"] == "old"
    assert [r["id"] for r in first] == ["old"]
    assert len(scans) == 1
    assert workers._scan.spacing(1.0) == 6.0
    clock[0] += 6.0
    workers._ready("pending", 1.0)
    assert len(scans) == 2


def test_cheap_scan_keeps_one_second_refill(tmp_path):
    from lifeworld.model_service.archive_workers import SharedScan

    clock = [0.0]
    calls = []
    scan = SharedScan(lambda: calls.append(1) or [], interval=10, clock=lambda: clock[0])
    scan.get(1.0)
    clock[0] += 1.01
    scan.get(1.0)
    assert len(calls) == 2  # a fast scan does not slow the 1 s refill
