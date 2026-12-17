import json
from pathlib import Path
import sys

import pytest

from lifeworld.plugins.build_progress import build_stage
from lifeworld.plugins.packaging import PackageBuildError
from lifeworld.plugins.python_build import _run


def test_subprocess_retains_exact_failure_phase_and_full_log(tmp_path, capsys):
    command = [
        sys.executable,
        "-c",
        """import json
print(json.dumps(dict(event="build-stage",stage="opening-history",title="开场历史执行",status="started")), flush=True)
print(json.dumps(dict(status="failed",stage="opening-history",error="salary_aug: invalid command")), flush=True)
raise SystemExit(1)
""",
    ]
    log = tmp_path / "integration.log"
    with pytest.raises(PackageBuildError, match="salary_aug") as error:
        _run(command, cwd=Path.cwd(), logfile=log, progress=True)
    assert error.value.stage == "opening-history"
    assert "salary_aug" in log.read_text()
    assert '"build-stage"' in capsys.readouterr().err


def test_stage_wraps_input_error_with_owned_phase(capsys):
    with pytest.raises(PackageBuildError) as error:
        with build_stage("task-input"):
            raise ValueError("missing persona_fields")
    assert error.value.stage == "task-input"
    assert str(error.value) == "missing persona_fields"


def test_opening_heartbeat_while_no_business_call_completes(monkeypatch, capsys):
    import time
    from lifeworld.plugins import opening_progress

    monkeypatch.setattr(opening_progress, "PROGRESS_INTERVAL_SEC", 0.01)
    with build_stage("opening-history") as report:
        report(
            settled_at="2026-08-31T20:00:00+08:00",
            handoff_at="2026-09-01T08:30:00+08:00",
        )
        time.sleep(0.05)
    rows = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    beats = [row for row in rows if row["event"] == "build-progress"]
    assert len(beats) >= 3
    assert all(row["timeout_sec"] == 900 for row in beats)
    assert beats[-1]["handoff_at"] == "2026-09-01T08:30:00+08:00"
    assert rows[-1]["status"] == "completed"


def test_opening_deadline_kills_stuck_worker_and_keeps_phase(tmp_path, monkeypatch):
    from lifeworld.plugins import opening_progress

    monkeypatch.setattr(opening_progress, "OPENING_TIMEOUT_SEC", 0.1)
    command = [
        sys.executable,
        "-c",
        """import json,time
print(json.dumps(dict(event="build-stage",stage="opening-history",title="开场历史执行",status="started")),flush=True)
time.sleep(30)
""",
    ]
    log = tmp_path / "integration.log"
    with pytest.raises(
        PackageBuildError, match="Opening history timed out after 0.1"
    ) as caught:
        _run(command, cwd=tmp_path, logfile=log, progress=True)
    assert caught.value.stage == "opening-history"
    assert "timed out after 0.1" in log.read_text()


def test_completed_opening_does_not_timeout_later_stage(tmp_path, monkeypatch):
    from lifeworld.plugins import opening_progress

    monkeypatch.setattr(opening_progress, "OPENING_TIMEOUT_SEC", 0.1)
    command = [
        sys.executable,
        "-c",
        """import json,time
for status in ["started","completed"]:
 print(json.dumps(dict(event="build-stage",stage="opening-history",title="开场历史执行",status=status)),flush=True)
time.sleep(0.3)
print("finished",flush=True)
""",
    ]
    _run(command, cwd=tmp_path, logfile=tmp_path / "log", progress=True)
    assert "finished" in (tmp_path / "log").read_text()
