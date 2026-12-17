"""Private session-stop ordering; real kernel freezer behavior needs the UML probe."""

import asyncio
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from lifeworld.time_runtime import guest_process, guest_session


def test_work_modes_are_explicitly_separated():
    restricted = guest_session.launch_argv(["/bin/true"], 1000, 1000, work=True)
    cli = guest_session.launch_argv(
        ["/bin/true"], 1000, 1000, work=True, unrestricted_work=True
    )
    desktop = guest_session.launch_argv(["/bin/true"], 1000, 1000)
    assert restricted[5] == "work"
    assert cli[5] == "controller"
    assert desktop[5] == "desktop"


@pytest.mark.asyncio
async def test_primary_force_freezes_all_users_before_kill_and_reuses_first_receipt():
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.primary = "main"
    endpoint.processes = {"main": SimpleNamespace(pid=42, poll=lambda: None)}
    endpoint.emit = AsyncMock()
    events = []

    def freeze():
        events.append("frozen")
        return 50

    def kill(pid, sig):
        assert (pid, sig) == (42, signal.SIGKILL)
        assert endpoint.users_frozen_ns == 50 and endpoint.terminal
        events.append("killed")

    with (
        patch.object(guest_process, "freeze_users", side_effect=freeze),
        patch.object(guest_process.os, "killpg", side_effect=kill),
    ):
        for identity in ("stop-1", "stop-2"):
            await endpoint.dispatch(
                {
                    "id": identity,
                    "method": "signal",
                    "params": {"process": "main", "signal": int(signal.SIGKILL)},
                }
            )
    assert events == ["frozen", "killed", "killed"]
    assert all(call.args[0]["ok"] for call in endpoint.emit.call_args_list)


@pytest.mark.asyncio
async def test_subprocess_force_does_not_freeze_the_user_session():
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.primary = "main"
    endpoint.processes = {"child": SimpleNamespace(pid=43, poll=lambda: None)}
    endpoint.emit = AsyncMock()
    with (
        patch.object(guest_process, "freeze_users") as freeze,
        patch.object(guest_process.os, "killpg") as kill,
    ):
        await endpoint.dispatch(
            {
                "id": "stop-child",
                "method": "signal",
                "params": {"process": "child", "signal": int(signal.SIGKILL)},
            }
        )
    freeze.assert_not_called()
    kill.assert_called_once_with(43, signal.SIGKILL)
    assert not endpoint.terminal and endpoint.users_frozen_ns is None


@pytest.mark.asyncio
async def test_primary_exit_retains_actual_earlier_user_freeze_time():
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.primary = "main"
    endpoint.users_frozen_ns = 50
    endpoint.input_locks["main"] = asyncio.Lock()
    endpoint.drain_at_exit = AsyncMock()
    endpoint.emit = AsyncMock()
    process = SimpleNamespace(
        poll=lambda: -9, stdin=Mock(), stdout=Mock(), stderr=Mock()
    )
    with (
        patch.object(guest_process, "ready", new=AsyncMock()),
        patch.object(guest_process.os, "close"),
        patch.object(guest_process.time, "time_ns", return_value=80),
        patch.object(
            guest_process,
            "freeze_filesystem",
            return_value={"users_frozen_ns": 50, "filesystem_frozen_ns": 90},
        ) as freeze,
    ):
        await endpoint.exited("main", process, 44)
    freeze.assert_called_once_with(users_frozen_ns=50)
    assert endpoint.emit.call_args.args[0]["snapshot"] == {
        "observed_exit_ns": 80,
        "users_frozen_ns": 50,
        "filesystem_frozen_ns": 90,
    }
    assert endpoint.drain_at_exit.call_count == 2


def test_freeze_waits_for_kernel_event_and_filesystem_preserves_its_receipt(tmp_path):
    (tmp_path / "cgroup.events").write_text("populated 1\nfrozen 0\n")
    poller = Mock()

    def became_frozen():
        (tmp_path / "cgroup.events").write_text("populated 1\nfrozen 1\n")
        return []

    poller.poll.side_effect = became_frozen
    with (
        patch.object(guest_session, "GROUP", tmp_path),
        patch.object(guest_session.select, "poll", return_value=poller),
        patch.object(guest_session.time, "time_ns", return_value=50),
    ):
        assert guest_session.freeze_users() == 50
    poller.poll.assert_called_once()
    assert (tmp_path / "cgroup.freeze").read_text() == "1\n"
    with (
        patch.object(guest_session, "freeze_users") as freeze,
        patch.object(guest_session.fcntl, "ioctl") as ioctl,
        patch.object(guest_session.time, "time_ns", return_value=90),
    ):
        result = guest_session.freeze_filesystem(users_frozen_ns=50)
    freeze.assert_not_called()
    assert ioctl.call_args.args[1] == guest_session.FIFREEZE
    assert result == {"users_frozen_ns": 50, "filesystem_frozen_ns": 90}


@pytest.mark.asyncio
async def test_inspection_requires_terminal_and_cannot_restart_primary():
    endpoint = guest_process.ProcessEndpoint(-1, uid=1000, gid=1000, home="/home/user")
    endpoint.emit = AsyncMock()
    with patch.object(
        guest_process,
        "begin_inspection",
        return_value={"inspection": True, "previous_work_reaped": True},
    ) as inspect:
        await endpoint.dispatch({"id": "early", "method": "inspection", "params": {}})
        assert not endpoint.emit.call_args.args[0]["ok"]
        inspect.assert_not_called()
        endpoint.primary = "ended"
        endpoint.terminal = True
        await endpoint.dispatch({"id": "inspect", "method": "inspection", "params": {}})
        assert endpoint.emit.call_args.args[0]["ok"] and endpoint.inspection
        inspect.assert_called_once()
        await endpoint.dispatch(
            {
                "id": "primary-again",
                "method": "spawn",
                "params": {
                    "argv": ["/bin/cat"],
                    "env": {},
                    "cwd": "/home/user",
                    "episode_primary": True,
                },
            }
        )
        assert not endpoint.emit.call_args.args[0]["ok"]
        await endpoint.dispatch(
            {"id": "inspect-again", "method": "inspection", "params": {}}
        )
        assert not endpoint.emit.call_args.args[0]["ok"]


def test_inspection_kills_work_before_thawing_desktop(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "cgroup.events").write_text("populated 0\n")
    seen = []

    def thaw(fd, operation, value):
        assert (work / "cgroup.kill").read_text() == "1\n"
        assert not (tmp_path / "cgroup.freeze").exists()
        assert operation == 0xC0045878
        seen.append("thawed")

    with (
        patch.object(guest_session, "GROUP", tmp_path),
        patch.object(guest_session.fcntl, "ioctl", side_effect=thaw),
    ):
        assert guest_session.begin_inspection()["previous_work_reaped"]
    assert seen == ["thawed"] and (tmp_path / "cgroup.freeze").read_text() == "0\n"
