"""P-1 client: `cells` / `group_by` expand locally, dry-run reports the plan,
and each group is submitted as explicit build cells."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "cells_submitter", ROOT / "harbor/scripts/submit_experiment_groups.py"
)
submitter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(submitter)

ALL = ["claude-code", "codex", "dsh", "openclaw", "opencode", "openhands-sdk"]


def config(tmp_path, **extra):
    path = tmp_path / "experiment.json"
    path.write_text(
        json.dumps(
            {
                "name_prefix": "cells-test",
                "models": ["A", "B"],
                "harnesses": ALL,
                "task_ids": ["t1", "t2", "t3"],
                "package_root": str(tmp_path),
                **extra,
            }
        )
    )
    return path


CELLS = {
    "include": [{"models": ["A"], "task_ids": ["t1", "t2"], "harnesses": ["*"]}],
    "exclude": [{"models": ["A"], "task_ids": ["t2"], "harnesses": ["dsh", "openclaw"]}],
    "explicit": [["t3", "B", "codex"]],
}


def test_expansion_union_minus_exclusions_plus_explicit(tmp_path):
    options = submitter.load_options(["--config", str(config(tmp_path, cells=CELLS))])
    cells = submitter.expand_config_cells(options, ["t1", "t2", "t3"])
    assert len(cells) == 6 + 4 + 1
    assert ("t2", "A", "dsh") not in cells and ("t3", "B", "codex") in cells
    by_model = submitter.cell_groups(options, cells)
    assert sorted(by_model) == ["A", "B"] and len(by_model["B"]) == 1
    options["group_by"] = "none"
    assert list(submitter.cell_groups(options, cells)) == [""]
    summary = submitter.cell_summary(cells)
    assert summary["by_model"] == {"A": 10, "B": 1}
    assert summary["by_harness"]["codex"] == 3 and summary["by_harness"]["dsh"] == 1


@pytest.mark.parametrize(
    "extra, message",
    [
        ({"group_by": "none"}, "group_by=none"),
        ({"group_by": "task"}, "group_by"),
        ({"cells": {"include": [{"models": ["C"], "task_ids": ["t1"], "harnesses": ["codex"]}]}}, "未列出|列出"),
        ({"cells": {"include": [{"models": ["A"], "task_ids": ["t1"]}]}}, "恰好包含"),
        ({"cells": {"explicit": [["t1", "A"]]}}, "explicit"),
        ({"cells": {"exclude": [{"models": ["A"], "task_ids": ["t1"], "harnesses": ["codex"]}]}}, "至少"),
        ({"cells": {"other": []}}, "只能包含"),
    ],
)
def test_invalid_cells_are_rejected_locally(tmp_path, extra, message):
    with pytest.raises(ValueError, match=message):
        submitter.load_options(["--config", str(config(tmp_path, **extra))])


def test_unknown_task_and_empty_expansion(tmp_path):
    options = submitter.load_options(
        ["--config", str(config(tmp_path, cells={"explicit": [["t9", "A", "codex"]]}))]
    )
    with pytest.raises(ValueError, match="未选择的任务"):
        submitter.expand_config_cells(options, ["t1"])
    options = submitter.load_options(
        [
            "--config",
            str(
                config(
                    tmp_path,
                    cells={
                        "include": [{"models": ["A"], "task_ids": ["t1"], "harnesses": ["codex"]}],
                        "exclude": [{"models": ["A"], "task_ids": ["t1"], "harnesses": ["*"]}],
                    },
                )
            ),
        ]
    )
    with pytest.raises(ValueError, match="为空"):
        submitter.expand_config_cells(options, ["t1"])


def test_dry_run_prints_cell_count_and_distribution(tmp_path, capsys):
    options = submitter.load_options(["--config", str(config(tmp_path, cells=CELLS))])
    cells = submitter.expand_config_cells(options, ["t1", "t2", "t3"])
    submitter.print_cells_plan(options, cells)
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] and plan["cells"] == 11 and plan["tasks"] == 3
    assert plan["by_model"] == {"A": 10, "B": 1}
    assert set(plan["groups"]) == {"cells-test-A", "cells-test-B"}
    assert plan["groups"]["cells-test-B"]["cells"] == 1


class FakeClient:
    def __init__(self):
        self.sent = []

    def send(self, method, path, body, headers, timeout=None):
        payload = json.loads(body)
        self.sent.append(payload)
        trials = [
            {"package_id": BUILD_TASK[b], "model_name": m, "agent_name": h, "attempt_index": 1}
            for b, m, h in payload["cells"]["explicit"]
        ]
        return {"id": "exp-" + payload["name"], "name": payload["name"], "trials": trials}

    def call(self, path):
        raise AssertionError("not resumed in this test")


BUILD_TASK = {"b1": "t1", "b2": "t2", "b3": "t3"}


def test_groups_are_submitted_as_explicit_build_cells_and_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(submitter, "RECEIPTS", tmp_path / "runs")
    options = submitter.load_options(
        [
            "--config",
            str(
                config(
                    tmp_path,
                    cells=CELLS,
                    record_video_overrides={"t1": {"codex": False}, "t3": {"dsh": True}},
                )
            ),
        ]
    )
    cells = submitter.expand_config_cells(options, ["t1", "t2", "t3"])
    receipt = submitter.Receipt(tmp_path / "receipt.json", {"cells": cells})
    client = FakeClient()
    groups = submitter.submit_cell_groups(
        client, receipt, options, cells, {"t1": "b1", "t2": "b2", "t3": "b3"}
    )
    assert [g["name"] for g in groups] == ["cells-test-A", "cells-test-B"]
    a, b = client.sent
    assert len(a["cells"]["explicit"]) == 10 and "model" not in a["launch_selection"]
    assert b["cells"]["explicit"] == [["b3", "B", "codex"]]
    # Overrides go only to groups that hold the targeted (task, harness) cell.
    assert a["record_video_overrides"] == [
        {"task_build_id": "b1", "harness": "codex", "record_video": False}
    ]
    assert "record_video_overrides" not in b
    saved = json.loads((tmp_path / "receipt.json").read_text())
    assert len(saved["groups"]["cells:A"]["cells"]) == 10
