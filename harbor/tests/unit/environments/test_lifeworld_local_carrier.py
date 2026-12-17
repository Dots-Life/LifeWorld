"""v3.7 local backend: the native guest host is this machine."""

import asyncio
import types

import pytest

from harbor.environments.lifeworld import local_carrier
from harbor.environments.lifeworld.local_carrier import LocalHostCarrier
from harbor.environments.lifeworld.native_carrier import NativeCarrier


def _environment(**kwargs):
    environment = types.SimpleNamespace(
        session_id="local-session",
        carrier_kind="local",
        logger=None,
        _kwargs=kwargs,
    )
    environment._host_carrier = LocalHostCarrier(environment)
    return environment


def _started(environment):
    environment._host_carrier._started = True
    return environment._host_carrier


def test_commands_run_on_this_host_with_their_exit_status():
    carrier = _started(_environment())
    assert asyncio.run(carrier.command("echo hello; echo world", 10)) == "hello\nworld\n"
    with pytest.raises(RuntimeError, match="lifecycle command failed"):
        asyncio.run(carrier.command("echo oops >&2; exit 3", 10))


def test_commands_require_start():
    carrier = LocalHostCarrier(_environment())
    with pytest.raises(RuntimeError, match="has not been started"):
        asyncio.run(carrier.command("true", 10))


def test_command_timeout_kills_the_script():
    carrier = _started(_environment())
    with pytest.raises(RuntimeError):
        asyncio.run(carrier.command("sleep 30", 1))


def test_connection_must_stay_on_this_host():
    carrier = _started(_environment())
    local = {"private_url": "http://127.0.0.1:1/x", "cua_url": "http://localhost:2/y"}
    assert asyncio.run(carrier.connect(local)) == local
    with pytest.raises(RuntimeError, match="outside the local host"):
        asyncio.run(
            carrier.connect({"private_url": "http://10.1.2.3:1/x", "cua_url": "http://127.0.0.1:2"})
        )
    assert carrier.control_host == "127.0.0.1"


def test_start_explains_missing_network_capabilities(monkeypatch):
    environment = _environment()
    monkeypatch.setattr(local_carrier.os, "geteuid", lambda: 0)
    monkeypatch.setattr(local_carrier.shutil, "which", lambda tool: "/usr/bin/" + tool)
    monkeypatch.setattr(local_carrier, "_has_capability", lambda name: name != "NET_ADMIN")
    with pytest.raises(RuntimeError, match="CAP_NET_ADMIN.*--cap-add NET_ADMIN"):
        asyncio.run(environment._host_carrier.start(False))


def test_start_requires_nftables(monkeypatch):
    environment = _environment()
    monkeypatch.setattr(local_carrier.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        local_carrier.shutil, "which", lambda tool: None if tool == "nft" else "/usr/bin/" + tool
    )
    with pytest.raises(RuntimeError, match="install nftables"):
        asyncio.run(environment._host_carrier.start(False))


def test_stop_removes_only_this_runs_files(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    monkeypatch.setattr(local_carrier, "RUNS_ROOT", runs)
    environment = _environment()
    carrier = _started(environment)
    run_id = "computer-" + "a" * 24
    other = "computer-" + "b" * 24
    for name in (run_id, other):
        (runs / name).mkdir(parents=True)
        for suffix in (".json", ".log"):
            (runs / (name + suffix)).write_text("x")
    environment._native_carrier = types.SimpleNamespace(run_id=run_id)
    asyncio.run(carrier.stop(delete=True))
    assert sorted(path.name for path in runs.iterdir()) == [other, other + ".json", other + ".log"]


def test_stop_rejects_an_unexpected_run_id(tmp_path, monkeypatch):
    monkeypatch.setattr(local_carrier, "RUNS_ROOT", tmp_path)
    environment = _environment()
    carrier = _started(environment)
    environment._native_carrier = types.SimpleNamespace(run_id="../etc")
    with pytest.raises(RuntimeError, match="unexpected native run id"):
        asyncio.run(carrier.stop(delete=True))


def test_lifeworld_local_type_resolves_to_the_local_environment():
    from harbor.environments.factory import EnvironmentFactory
    from harbor.environments.lifeworld import LifeWorldLocalEnvironment
    from harbor.models.environment_type import EnvironmentType

    environment_class = EnvironmentFactory._get_environment_class(
        EnvironmentType("lifeworld-local")
    )
    assert environment_class is LifeWorldLocalEnvironment
    assert environment_class.carrier_kind == "local"
    assert environment_class.type() is EnvironmentType.LIFEWORLD_LOCAL


def test_only_the_local_backend_accepts_a_file_bundle():
    digest = "a" * 64
    remote = _environment(native_bundle={"url": "file:///srv/b.tar.zst", "sha256": digest})
    remote.carrier_kind = "nexsandbox"
    with pytest.raises(ValueError, match="require the local backend"):
        asyncio.run(NativeCarrier(remote).provision())

    scripts = []

    class Host:
        def taint(self):
            pass

        async def command(self, script, timeout):
            scripts.append(script)
            return '{"bundle_source":"local"}\n'

    local = _environment(native_bundle={"url": "file:///srv/b.tar.zst", "sha256": digest})
    local._host_carrier = Host()
    carrier = NativeCarrier(local)
    asyncio.run(carrier.provision())
    assert carrier.bundle_source == "local"
    assert "baked=pathlib.Path('/srv/b.tar.zst')" in scripts[0]
    assert "local runtime bundle digest mismatch" in scripts[0]
