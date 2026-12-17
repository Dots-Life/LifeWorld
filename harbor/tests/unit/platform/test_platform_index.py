"""Unit tests for P-1 SQLite WAL derived platform index and TrialStore scan cache."""

from __future__ import annotations

import json
from pathlib import Path

from harbor.platform.index import PlatformIndex
from harbor.platform.trials import TrialStore


def test_platform_index_experiments_pagination_and_corruption_recovery(tmp_path: Path) -> None:
    db = tmp_path / "platform" / "index.sqlite"
    idx = PlatformIndex(db)
    for i in range(5):
        idx.upsert_experiment_summary(
            {
                "name": f"exp-{i}",
                "submitted_at": 1000.0 + i,
                "state": "done",
                "trials": 4,
                "tasks_count": 4,
                "scored": 4,
                "faulted": 0,
                "failed": 0,
                "avg_reward": 0.5 + i * 0.1,
            },
            mtime_sig=f"sig-{i}",
        )

    page1, cursor = idx.list_experiments(limit=2)
    assert [r["name"] for r in page1] == ["exp-4", "exp-3"]
    assert cursor is not None

    page2, cursor2 = idx.list_experiments(limit=2, cursor=cursor)
    assert [r["name"] for r in page2] == ["exp-2", "exp-1"]
    assert cursor2 is not None

    page3, cursor3 = idx.list_experiments(limit=2, cursor=cursor2)
    assert [r["name"] for r in page3] == ["exp-0"]
    assert cursor3 is None

    # Cache hit on matching mtime_sig, miss on changed mtime_sig.
    assert idx.get_experiment_summary("exp-4", expected_mtime_sig="sig-4") is not None
    assert idx.get_experiment_summary("exp-4", expected_mtime_sig="sig-changed") is None

    # Delete removes experiment and bumps revision.
    rev_before = idx.revision
    idx.delete_experiment("exp-2")
    assert idx.revision > rev_before
    all_rows, _ = idx.list_experiments()
    assert "exp-2" not in {r["name"] for r in all_rows}
    idx.close()

    # Corrupt index file is wiped & rebuilt transparently.
    db.write_bytes(b"corrupt-sqlite-header")
    idx2 = PlatformIndex(db)
    assert idx2.list_experiments()[0] == []
    idx2.close()


def test_platform_index_terminal_attempt_freeze_and_composite_query(tmp_path: Path) -> None:
    idx = PlatformIndex(tmp_path / "index.sqlite")
    row_done = {
        "id": "s1:a1",
        "experiment_id": "exp-a",
        "store_id": "s1",
        "package_id": "task-1",
        "model_name": "m1",
        "agent_name": "codex",
        "attempt_index": 1,
        "state": "completed",
        "trial_status": "SCORED",
        "verifier_result": {"rewards": {"lifeworld_score": 0.9}},
        "created_at": "2026-12-14T00:00:00+00:00",
        "trial_dir": "/tmp/t1",
    }
    row_run = {
        **row_done,
        "id": "s2:a1",
        "store_id": "s2",
        "task_id": "task-2",
        "package_id": "task-2",
        "state": "running",
        "trial_status": None,
    }
    idx.upsert_attempt(row_done, mtime_sig="m1", is_terminal=True)
    idx.upsert_attempt(row_run, mtime_sig="m2", is_terminal=False)

    # Terminal attempt hits cache; non-terminal attempt never returns stale freeze.
    assert idx.get_cached_attempt("s1:a1", expected_mtime_sig="m1") == row_done
    assert idx.get_cached_attempt("s1:a1", expected_mtime_sig="m-new") is None
    assert idx.get_cached_attempt("s2:a1", expected_mtime_sig="m2") is None

    queried = idx.query_attempts(experiment_ids=["exp-a"], state="completed", harness="codex")
    assert [r["id"] for r in queried] == ["s1:a1"]
    idx.close()


def test_trial_store_scan_uses_ttl_cache_and_invalidation(tmp_path: Path, monkeypatch) -> None:
    trials_dir = tmp_path / "trials"
    t1 = trials_dir / "exp1" / "task1" / "codex"
    t1.mkdir(parents=True)
    (t1 / "config.json").write_text(json.dumps({}), encoding="utf-8")
    (t1 / "result.json").write_text(json.dumps({}), encoding="utf-8")

    # Avoid loading the full engine renderer in this unit test.
    monkeypatch.setattr("harbor.platform.trials.load_renderer", lambda _p: object())
    store = TrialStore(trials_dir, tmp_path / "engine", scan_ttl_sec=60.0)
    first = store.scan()
    assert len(first) == 1

    # Adding a second trial within TTL returns cached result until invalidated.
    t2 = trials_dir / "exp1" / "task2" / "codex"
    t2.mkdir(parents=True)
    (t2 / "config.json").write_text(json.dumps({}), encoding="utf-8")
    (t2 / "result.json").write_text(json.dumps({}), encoding="utf-8")
    assert len(store.scan()) == 1

    store.invalidate()
    assert len(store.scan()) == 2
