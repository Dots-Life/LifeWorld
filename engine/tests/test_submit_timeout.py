"""Optional real-time budgets survive standard group creation and append."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "timeout_submitter", ROOT / "harbor/scripts/submit_experiment_groups.py"
)
submitter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(submitter)


def options(tmp_path, **extra):
    path = tmp_path / "experiment.json"
    path.write_text(
        json.dumps(
            {
                "name_prefix": "timeout-test",
                "models": ["model"],
                "harnesses": ["codex"],
                "task_ids": ["task-a"],
                "package_root": str(tmp_path),
                **extra,
            }
        )
    )
    return path


def test_omitted_budget_keeps_the_old_submission_shape(tmp_path):
    selected = submitter.load_options(["--config", str(options(tmp_path))])
    assert "agent_timeout_sec" not in submitter.selected_launch_options(selected)
    assert submitter.timeout_override_payload(selected, ["task-a"], ["build-a"]) == []


@pytest.mark.parametrize(
    "value", [True, False, 0, -1, "43200", None, float("nan"), float("inf"), 604801]
)
def test_invalid_timeout_is_rejected_locally(tmp_path, value):
    with pytest.raises(ValueError, match="有限秒数"):
        submitter.load_options(
            ["--config", str(options(tmp_path, agent_timeout_sec=value))]
        )


def test_cli_group_override_and_unknown_trial_targets(tmp_path):
    path = options(
        tmp_path,
        agent_timeout_sec=36000,
        agent_timeout_overrides={"task-a": {"codex": 54000}},
    )
    selected = submitter.load_options(
        ["--config", str(path), "--agent-timeout-sec", "43200"]
    )
    assert submitter.selected_launch_options(selected)["agent_timeout_sec"] == 43200
    assert submitter.timeout_override_payload(selected, ["task-a"], ["build-a"]) == [
        {
            "task_build_id": "build-a",
            "harness": "codex",
            "agent_timeout_sec": 54000,
        }
    ]
    selected["agent_timeout_overrides"]["missing"] = {"codex": 100}
    with pytest.raises(ValueError, match="未选择的任务"):
        submitter.validate_video_tasks(selected, ["task-a"])
    with pytest.raises(ValueError, match="Harness"):
        submitter.load_options(
            [
                "--config",
                str(
                    options(
                        tmp_path, agent_timeout_overrides={"task-a": {"other": 100}}
                    )
                ),
            ]
        )


def test_pipeline_preserves_budget_on_create_append_and_resume(tmp_path):
    selected = submitter.load_options(
        [
            "--config",
            str(
                options(
                    tmp_path,
                    agent_timeout_sec=43200,
                    agent_timeout_overrides={
                        "task-a": {"codex": 54000},
                        "task-b": {"codex": 3600},
                    },
                )
            ),
        ]
    )
    requests, trials = [], []

    class Client:
        def send(self, method, path, data, headers, timeout):
            payload = json.loads(data)
            requests.append((path, payload))
            for build in payload["task_build_ids"]:
                trials.append(
                    {
                        "package_id": build.replace("build", "task"),
                        "agent_name": "codex",
                        "attempt_index": 1,
                    }
                )
            return {
                "id": "experiment-timeout",
                "name": "timeout-test-model",
                "trials": trials,
            }

    receipt = submitter.Receipt(tmp_path / "receipt.json", {"test": True})
    pipeline = submitter.ExperimentPipeline(Client(), receipt, selected)
    pipeline.join({"task-a": "build-a", "task-b": "build-b"})
    assert requests[0][1]["launch_selection"]["agent_timeout_sec"] == 43200
    assert requests[0][1]["agent_timeout_overrides"] == [
        {
            "task_build_id": "build-a",
            "harness": "codex",
            "agent_timeout_sec": 54000,
        }
    ]
    assert requests[1][1]["agent_timeout_overrides"] == [
        {
            "task_build_id": "build-b",
            "harness": "codex",
            "agent_timeout_sec": 3600,
        }
    ]
    pipeline.join({"task-a": "build-a", "task-b": "build-b"})
    assert len(requests) == 2
