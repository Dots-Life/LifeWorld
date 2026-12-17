"""Optional video choices survive the standard submission and append paths."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "video_submitter", ROOT / "harbor/scripts/submit_experiment_groups.py"
)
submitter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(submitter)


def options(tmp_path, **extra):
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps({
        "name_prefix": "video-test", "models": ["model"], "harnesses": ["codex"],
        "task_ids": ["task-a"], "package_root": str(tmp_path), **extra,
    }))
    return path


def test_omitted_video_does_not_change_old_submission(tmp_path):
    selected = submitter.load_options(["--config", str(options(tmp_path))])
    assert "record_video" not in submitter.selected_launch_options(selected)
    assert submitter.video_override_payload(selected, ["task-a"], ["build-a"]) == []


def test_false_and_per_trial_override_survive_cli_and_resolution(tmp_path):
    path = options(tmp_path, record_video=True,
                   record_video_overrides={"task-a": {"codex": True}})
    selected = submitter.load_options(["--config", str(path), "--no-record-video"])
    assert submitter.selected_launch_options(selected)["record_video"] is False
    submitter.validate_video_tasks(selected, ["task-a"])
    assert submitter.video_override_payload(selected, ["task-a"], ["build-a"]) == [{
        "task_build_id": "build-a", "harness": "codex", "record_video": True,
    }]


@pytest.mark.parametrize("value", [0, 1, "false", None])
def test_config_rejects_non_boolean_video(tmp_path, value):
    with pytest.raises(ValueError, match="布尔值"):
        submitter.load_options(["--config", str(options(tmp_path, record_video=value))])


def test_unknown_task_and_harness_overrides_fail_explicitly(tmp_path):
    with pytest.raises(ValueError, match="Harness"):
        submitter.load_options(["--config", str(options(
            tmp_path, record_video_overrides={"task-a": {"other": False}}
        ))])
    selected = submitter.load_options(["--config", str(options(
        tmp_path, record_video_overrides={"other": {"codex": False}}
    ))])
    with pytest.raises(ValueError, match="未选择的任务"):
        submitter.validate_video_tasks(selected, ["task-a"])


def test_missing_harness_reports_required_field_before_override(tmp_path):
    with pytest.raises(ValueError, match="必须配置 harnesses"):
        submitter.load_options(["--config", str(options(
            tmp_path, harnesses=None, record_video_overrides={"task-a": {"codex": False}}
        ))])


def test_pipeline_preserves_overrides_on_create_and_append(tmp_path):
    selected = submitter.load_options(["--config", str(options(
        tmp_path, record_video=False, record_video_overrides={
            "task-a": {"codex": True}, "task-b": {"codex": False},
        },
    ))])
    requests, trials = [], []

    class Client:
        def send(self, method, path, data, headers, timeout):
            payload = json.loads(data)
            requests.append((path, payload))
            for build in payload["task_build_ids"]:
                trials.append({"package_id": build.replace("build", "task"),
                               "agent_name": "codex", "attempt_index": 1})
            return {"id": "experiment-video", "name": "video-test-model", "trials": trials}

    receipt = submitter.Receipt(tmp_path / "receipt.json", {"test": True})
    pipeline = submitter.ExperimentPipeline(Client(), receipt, selected)
    pipeline.join({"task-a": "build-a", "task-b": "build-b"})
    assert requests[0][1]["launch_selection"]["record_video"] is False
    assert requests[0][1]["record_video_overrides"][0]["record_video"] is True
    assert requests[1][1]["record_video_overrides"] == [{
        "task_build_id": "build-b", "harness": "codex", "record_video": False,
    }]
    pipeline.join({"task-a": "build-a", "task-b": "build-b"})
    assert len(requests) == 2
