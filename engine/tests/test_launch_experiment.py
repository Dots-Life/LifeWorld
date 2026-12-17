import importlib.util
import json
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "harbor/scripts/launch_experiment.py"
spec = importlib.util.spec_from_file_location("experiment_launcher", SOURCE)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class Client:
    url = "http://platform.test"

    def __init__(self):
        self.calls = []

    def call(self, path, body=None, **kwargs):
        self.calls.append((path, body))
        if path == "/openapi.json":
            return {"paths": {"/api/experiments": {}}}
        if path.endswith("launch-options"):
            return {}
        if path == "/api/development/tasks":
            return {"id": "task-1"}
        if path.endswith("/runs"):
            assert body["start_preview"] is False
            return {"id": "build-1"}
        if path.startswith("/api/development/task-builds/"):
            return {"state": "compiled"}
        if path == "/api/experiments":
            return {
                "name": body["name"],
                "id": "experiment-1",
                "trials": [
                    {
                        "id": "preview-1",
                        "package_id": "task",
                        "state": "queued",
                        "artifact_subdir": body["name"] + "/task",
                    }
                ],
            }
        raise AssertionError(path)


def test_prepare_then_resume_keeps_upload_and_build_and_submits_named_batch(tmp_path):
    task = tmp_path / "task"
    task.mkdir()
    (task / "task.json").write_text('{"task_id":"task"}')
    client = Client()
    options = dict(
        name="首次实验",
        tasks=[str(task)],
        upload_ids=[],
        build_ids=[],
        selection={"harness": "codex"},
        receipt_path=tmp_path / "receipt.json",
    )
    assert launcher.run(client, **options, prepare_only=True)["prepared"]
    assert not any(path == "/api/experiments" for path, _ in client.calls)
    result = launcher.run(client, **options)
    assert result["trials"][0]["artifacts"] == "首次实验/task"
    assert sum(path == "/api/development/tasks" for path, _ in client.calls) == 1
    assert sum(path.endswith("/runs") for path, _ in client.calls) == 1
    data = json.loads(options["receipt_path"].read_text())
    assert data["request"]["launch_selection"]["harness"] == "codex"
    (task / "task.json").write_text('{"task_id":"changed"}')
    with pytest.raises(ValueError, match="实验配置不同"):
        launcher.run(client, **options)


def test_old_platform_fails_before_any_mutation(tmp_path):
    class Old(Client):
        def call(self, path, body=None, **kwargs):
            assert path == "/openapi.json" and body is None
            return {"paths": {}}

    with pytest.raises(RuntimeError, match="尚未部署"):
        launcher.run(
            Old(),
            name="test",
            tasks=[],
            upload_ids=[],
            build_ids=["build-1"],
            selection={},
            receipt_path=tmp_path / "receipt.json",
        )


def test_one_request_contains_all_selected_harnesses(tmp_path):
    client = Client()
    result = launcher.run(
        client,
        name="matrix",
        tasks=[],
        upload_ids=[],
        build_ids=["build-1"],
        selection={"model": "test"},
        harnesses=["codex", "opencode"],
        concurrency=12,
        receipt_path=tmp_path / "r.json",
    )
    body = next(body for path, body in client.calls if path == "/api/experiments")
    assert body["harnesses"] == ["codex", "opencode"]
    assert "harness" not in body["launch_selection"]
    assert body["concurrency"] == 12
    assert result["id"] == "experiment-1"


def test_infrastructure_retry_policy_is_part_of_request_and_receipt(tmp_path):
    client = Client()
    policy = {"max_retries": 3, "backoff_sec": 30, "max_backoff_sec": 300}
    receipt = tmp_path / "retry.json"
    launcher.run(
        client, name="retry", tasks=[], upload_ids=[], build_ids=["build-1"],
        selection={"model": "test"}, receipt_path=receipt,
        infrastructure_retry=policy,
    )
    body = next(body for path, body in client.calls if path == "/api/experiments")
    assert body["infrastructure_retry"] == policy
    assert json.loads(receipt.read_text())["specification"]["infrastructure_retry"] == policy


def test_wait_does_not_finish_in_the_gap_before_a_retry_is_created(tmp_path, monkeypatch):
    class Retrying(Client):
        def call(self, path, body=None, **kwargs):
            if path == "/api/experiments/experiment-1":
                self.calls.append((path, body))
                return {"name": "retry-wait", "id": "experiment-1", "trials": [
                    {"id": "preview-2", "package_id": "task", "state": "completed", "artifact_subdir": "retry-wait/task/attempts/attempt-002"}
                ]}
            result = super().call(path, body, **kwargs)
            if path == "/api/experiments":
                result["trials"][0].update(state="failed", infra_retry_pending=True)
            return result

    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    client = Retrying()
    result = launcher.run(client, name="retry-wait", tasks=[], upload_ids=[], build_ids=["build-1"], selection={}, receipt_path=tmp_path / "wait.json", wait=True)
    assert result["trials"][0]["id"] == "preview-2"


@pytest.mark.parametrize("value", [0, -1, True, "12"])
def test_invalid_concurrency_is_rejected_before_platform_calls(tmp_path, value):
    client = Client()
    with pytest.raises(ValueError, match="并发"):
        launcher.run(
            client,
            name="invalid",
            tasks=[],
            upload_ids=[],
            build_ids=["b"],
            selection={},
            receipt_path=tmp_path / "r.json",
            concurrency=value,
        )
    assert not client.calls
