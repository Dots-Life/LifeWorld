"""Personal executions retain the computer; benchmark freezing stays separate."""

import asyncio
import json
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import time

import pytest

from lifeworld.time_runtime import guest_process
from lifeworld.time_runtime.daemon import NativeGuestService, RemoteProcess
from lifeworld.time_runtime.process import ProcessService
from tests.test_native_process_service import Device


class WorkspaceDevice(Device):
    def respond(self, request):
        if request["method"] == "workspace_abort_setup":
            self.emit({
                "kind": "reply", "id": request["id"], "ok": True,
                "result": {"kind": "workspace_execution", "work_reaped_ns": self.timestamp},
            })
            return
        if request["method"] != "workspace_next":
            return super().respond(request)
        # A real guest replies after the old execution's terminal signal is
        # already set. Immediate in-memory delivery hid this handoff race.
        asyncio.get_running_loop().call_later(
            0.02, self.emit,
            {
                "kind": "reply",
                "id": request["id"],
                "ok": True,
                "result": {
                    "episode": request["params"]["episode"],
                    "previous_work_reaped": True,
                },
            },
        )

    def end(self, process):
        self.emit(
            {
                "kind": "exit",
                "process": process.identity,
                "returncode": 0,
                "snapshot": {
                    "kind": "workspace_execution",
                    "observed_exit_ns": self.timestamp,
                    "work_reaped_ns": self.timestamp,
                },
            }
        )


@pytest.mark.asyncio
async def test_workspace_setup_failure_requires_guest_reap_before_next_execution():
    device = WorkspaceDevice()
    service = ProcessService(device)
    service.lifecycle = "workspace"
    service.on_workspace_exit = AsyncMock()
    device.emit({"kind": "ready", "uid": 1000, "gid": 1000, "home": "/home/user"})
    await service.ready
    try:
        await service.abort_workspace_setup()
        assert service.primary_id is None and service.terminal
        assert service.workspace_exit["kind"] == "workspace_execution"
        with pytest.raises(RuntimeError, match="episode ended"):
            await service.open(argv=["true"], env={}, cwd="/home/user", process_user="user")
        await service.next_workspace_episode()
        assert service.workspace_episode == 1 and not service.terminal
        service.on_workspace_exit.assert_awaited_once()
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reap_succeeds", [True, False])
async def test_workspace_setup_retirement_never_reports_success_without_reap(reap_succeeds):
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.workspace = endpoint.configured = True
    endpoint.emit = AsyncMock()
    with patch.object(guest_process, "retire_workspace_work",
            return_value={"kind": "workspace_execution", "work_reaped_ns": 90},
            side_effect=None if reap_succeeds else RuntimeError("descendant is still running")), \
         patch.object(guest_process, "freeze_filesystem") as freeze:
        request = {"id":"abort", "method":"workspace_abort_setup", "params":{}}
        if reap_succeeds:
            await endpoint.dispatch(request)
            assert endpoint.emit.call_args.args[0]["ok"] is True
        else:
            with pytest.raises(RuntimeError, match="descendant is still running"):
                await endpoint.dispatch(request)
            endpoint.emit.assert_not_called()
    freeze.assert_not_called()
    await endpoint.dispatch({"id":"next", "method":"workspace_next", "params":{"episode":1}})
    assert endpoint.emit.call_args.args[0]["ok"] == reap_succeeds


@pytest.mark.asyncio
async def test_two_executions_use_one_device_without_filesystem_freeze():
    device = WorkspaceDevice()
    service = ProcessService(device)
    service.lifecycle = "workspace"
    idle = AsyncMock()
    service.on_workspace_exit = idle
    device.emit({"kind": "ready", "uid": 1000, "gid": 1000, "home": "/home/user"})
    await service.ready
    try:
        previous = None
        for index in range(2):
            process = await service.open(
                argv=["true"],
                env={},
                cwd="/home/user",
                process_user="user",
                episode_primary=True,
            )
            assert process is not previous
            device.end(process)
            exited = await asyncio.wait_for(process.wait_exit(), 1)
            assert exited.finalization_world_time_ns is None
            assert service.snapshot is None
            assert not any(
                name.startswith("episode-finalization:") for name in device.clock.active
            )
            with pytest.raises(RuntimeError, match="episode ended"):
                await service.open(
                    argv=["false"], env={}, cwd="/home/user", process_user="user"
                )
            assert await service.next_workspace_episode() == {
                "episode": index + 1,
                "previous_work_reaped": True,
            }
            assert process.closed and not service.terminal
            previous = process
        assert idle.await_count == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_workspace_primary_exit_reaps_work_without_freezing_desktop_or_disk():
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.workspace = True
    endpoint.primary = "main"
    endpoint.input_locks["main"] = asyncio.Lock()
    endpoint.drain_at_exit = AsyncMock()
    endpoint.emit = AsyncMock()
    process = SimpleNamespace(
        poll=lambda: 0, stdin=Mock(), stdout=Mock(), stderr=Mock()
    )
    with (
        patch.object(guest_process, "ready", new=AsyncMock()),
        patch.object(guest_process.os, "close"),
        patch.object(guest_process.time, "time_ns", return_value=80),
        patch.object(guest_process, "freeze_filesystem") as freeze,
        patch.object(
            guest_process,
            "retire_workspace_work",
            return_value={"kind": "workspace_execution", "work_reaped_ns": 90},
        ) as reap,
    ):
        await endpoint.exited("main", process, 44)
    freeze.assert_not_called()
    reap.assert_called_once()
    assert endpoint.emit.call_args.args[0]["snapshot"] == {
        "kind": "workspace_execution",
        "observed_exit_ns": 80,
        "work_reaped_ns": 90,
    }
    await endpoint.dispatch(
        {"id": "next", "method": "workspace_next", "params": {"episode": 1}}
    )
    assert endpoint.emit.call_args.args[0]["ok"] is True
    assert endpoint.primary is None and not endpoint.terminal
    await endpoint.dispatch(
        {"id": "duplicate", "method": "workspace_next", "params": {"episode": 1}}
    )
    assert endpoint.emit.call_args.args[0]["ok"] is False


@pytest.mark.asyncio
async def test_workspace_cancel_does_not_freeze_the_entire_computer():
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.workspace = True
    endpoint.primary = "main"
    endpoint.processes["main"] = SimpleNamespace(pid=1234, poll=lambda: None)
    endpoint.emit = AsyncMock()
    with (
        patch.object(guest_process, "freeze_users") as freeze,
        patch.object(guest_process.os, "killpg") as kill,
    ):
        await endpoint.dispatch(
            {
                "id": "cancel",
                "method": "signal",
                "params": {"process": "main", "signal": int(signal.SIGKILL)},
            }
        )
    freeze.assert_not_called()
    kill.assert_called_once_with(1234, signal.SIGKILL)


@pytest.mark.asyncio
async def test_evaluation_cannot_enter_workspace_and_old_execution_ids_are_revoked(
    tmp_path,
):
    service = NativeGuestService(AsyncMock(), run_id="run", evidence_root=tmp_path)
    with pytest.raises(ValueError, match="cannot become personal"):
        await service.dispatch("/workspace/ready", {})
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.terminal = True
    endpoint.emit = AsyncMock()
    await endpoint.dispatch(
        {"id": "forbidden", "method": "workspace_next", "params": {"episode": 1}}
    )
    assert endpoint.emit.call_args.args[0]["ok"] is False
    service = NativeGuestService(
        AsyncMock(),
        run_id="workspace-test",
        evidence_root=tmp_path,
        lifecycle="workspace",
    )
    service.processes["old"] = RemoteProcess(None, "log", workspace_epoch=0)
    service.workspace.epoch = 1
    with pytest.raises(ValueError, match="retired workspace"):
        service.process("old")


@pytest.mark.parametrize(
    "field",
    ["instruction", "verifier", "requirements", "task_id", "development_smoke_fixture"],
)
def test_workspace_source_rejects_task_goal_and_evaluation_fields(tmp_path, field):
    from lifeworld.task_package.workspace import compile_workspace_spec

    (tmp_path / "workspace.json").write_text(json.dumps({field: "forbidden"}))
    with pytest.raises(ValueError, match="unknown Workspace"):
        compile_workspace_spec(tmp_path)


@pytest.mark.asyncio
async def test_native_controller_fence_expires_and_cannot_reclaim_old_authority(tmp_path):
    service = NativeGuestService(AsyncMock(), run_id="workspace-fence", evidence_root=tmp_path, lifecycle="workspace")
    workspace = service.workspace
    try:
        await workspace.lease(2, 30)
        workspace.authorize("2")
        with pytest.raises(PermissionError):
            workspace.authorize("1")
        workspace.lease_deadline = time.monotonic() - 1
        with pytest.raises(PermissionError):
            workspace.authorize("2")
        with pytest.raises(PermissionError):
            await workspace.lease(2, 30)
        await workspace.lease(3, 30)
        with pytest.raises(PermissionError):
            await workspace.lease(2, 30)
        workspace.authorize("3")
    finally:
        workspace.lease_watch.cancel()
        await asyncio.gather(workspace.lease_watch, return_exceptions=True)


def test_personal_file_observation_preserves_files_and_rejects_private_paths(tmp_path):
    import base64
    from lifeworld.time_runtime.workspace_files import read_user_files
    documents=tmp_path/'Documents';documents.mkdir()
    note=documents/'note.txt';note.write_text('kept across tasks')
    secret=tmp_path/'.config';secret.mkdir();(secret/'token').write_text('private credential fixture')
    (documents/'escape').symlink_to(secret/'token')
    listing=read_user_files(tmp_path,{'path':'Documents','mode':'list'})
    assert [row['name'] for row in listing['entries']]==['note.txt']
    data=read_user_files(tmp_path,{'path':'Documents/note.txt','mode':'read'})
    assert base64.b64decode(data['content_b64'])==b'kept across tasks' and note.read_text()=='kept across tasks'
    for path in ('.','/etc/passwd','Documents/../.config/token','.config/token','Documents//note.txt','Documents/escape'):
        with pytest.raises((ValueError,OSError)):
            read_user_files(tmp_path,{'path':path,'mode':'read'})
def test_personal_environment_metadata_has_no_task_difficulty():
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.task_package.input_contract import _task_metadata_projection
    from lifeworld.task_package.workspace import _workspace_metadata_projection

    assert _workspace_metadata_projection({}) == {}
    assert _workspace_metadata_projection({"purpose": "Personal computer"}) == {
        "purpose": "Personal computer"
    }
    with pytest.raises(AppPackageError, match="unknown Workspace metadata"):
        _workspace_metadata_projection({"difficulty": "L4"})
    with pytest.raises(AppPackageError, match="missing Task metadata"):
        _task_metadata_projection({})
    assert _task_metadata_projection({"difficulty": "L4"}) == {"difficulty": "L4"}
