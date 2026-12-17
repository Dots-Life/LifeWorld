import asyncio
from functools import wraps
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.guest import Artifact, NativeGuest
from lifeworld.time_runtime.host_daemon import load_config, serve
from lifeworld.time_runtime.network import GatewayNetwork, GatewayPolicy, GatewayPort
from lifeworld.time_runtime import network as network_module
from lifeworld.time_runtime.provider import GuestArtifacts, NativeProvider


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


def artifacts(tmp_path):
    path = tmp_path / "artifact"
    path.write_bytes(b"pinned fixture")
    item = Artifact(path, hashlib.sha256(path.read_bytes()).hexdigest())
    return GuestArtifacts(item, item, item, item)


def provider(tmp_path, **overrides):
    return NativeProvider(
        artifacts=overrides.pop("artifacts", artifacts(tmp_path)),
        directory=tmp_path / "run",
        network_policy=GatewayPolicy("192.168.254.0/30", (GatewayPort("tcp", 8080),)),
        world=overrides.pop("world", SimpleNamespace(bind=AsyncMock())),
        **overrides,
    )


@async_test
async def test_corrupt_artifact_cannot_bind_world(tmp_path):
    current = provider(tmp_path)
    current.artifacts.kernel.path.write_bytes(b"corrupt")
    with pytest.raises(RuntimeError, match="digest mismatch"):
        await current()
    current.world.bind.assert_not_awaited()
    assert not current.directory.exists()


@async_test
async def test_missing_network_capability_cannot_bind_world(tmp_path, monkeypatch):
    current = provider(tmp_path)
    start = AsyncMock(side_effect=RuntimeError("network permission denied"))
    close = AsyncMock()
    monkeypatch.setattr(GatewayNetwork, "start", start)
    monkeypatch.setattr(GatewayNetwork, "close", close)
    with pytest.raises(RuntimeError, match="permission denied"):
        await current()
    current.world.bind.assert_not_awaited()
    close.assert_awaited_once()


@async_test
async def test_world_rejection_releases_network(tmp_path, monkeypatch):
    current = provider(tmp_path)
    current.world.bind.side_effect = RuntimeError("World already bound")
    monkeypatch.setattr(GatewayNetwork, "start", AsyncMock())
    monkeypatch.setattr(GatewayNetwork, "evidence", AsyncMock())
    close = AsyncMock()
    monkeypatch.setattr(GatewayNetwork, "close", close)
    with pytest.raises(RuntimeError, match="already bound"):
        await current()
    close.assert_awaited_once()
    with pytest.raises(RuntimeError, match="second OS lifetime"):
        await current()


@async_test
async def test_cancel_network_start_finishes_then_cleans_owned_namespace(monkeypatch):
    network = GatewayNetwork(
        GatewayPolicy("192.168.254.0/30", (GatewayPort("tcp", 8080),))
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def start():
        entered.set()
        await release.wait()
        network.namespace_created = True

    closed = []

    async def close():
        closed.append(network.namespace_created)
        network.namespace_created = False

    monkeypatch.setattr(network, "_start", start)
    monkeypatch.setattr(network, "_close", close)
    task = asyncio.create_task(network.start())
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not closed
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True]
    assert not network.namespace_created


@pytest.mark.parametrize(
    "subnet",
    [
        "0.0.0.0/30",
        "127.0.0.0/30",
        "169.254.0.0/30",
        "10.0.0.0/24",
        "224.0.0.0/30",
        "::/126",
    ],
)
def test_gateway_rejects_unsafe_subnets(subnet):
    with pytest.raises(ValueError):
        GatewayPolicy(subnet, (GatewayPort("tcp", 8080),))


def test_manifest_requires_all_pinned_artifacts(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"kernel": {"path": "/kernel", "sha256": "a" * 64}}))
    with pytest.raises(ValueError, match="incompatible shape"):
        GuestArtifacts.load(manifest)


@async_test
async def test_concurrent_gateway_setup_is_serial_and_cancellation_releases_lock(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(network_module, "SETUP_LOCK", tmp_path / "setup.lock")
    first_entered, second_entered = asyncio.Event(), asyncio.Event()

    async def first():
        async with network_module.setup_lock():
            first_entered.set()
            await asyncio.Event().wait()

    async def second():
        async with network_module.setup_lock():
            second_entered.set()

    owner = asyncio.create_task(first())
    await first_entered.wait()
    waiter = asyncio.create_task(second())
    await asyncio.sleep(0.03)
    assert not second_entered.is_set()
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    await asyncio.wait_for(waiter, 1)
    assert second_entered.is_set()


@async_test
async def test_cleanup_reaps_network_after_control_failure(tmp_path):
    calendar = Calendar(
        0,
        AsyncMock(),
        AsyncMock(),
        participant_roles={1: "kernel", 2: "device", 3: "device"},
    )
    network = SimpleNamespace(evidence=AsyncMock(), close=AsyncMock())
    guest = NativeGuest(SimpleNamespace(directory=tmp_path), calendar, network=network)
    guest.clock = SimpleNamespace(
        close=AsyncMock(side_effect=RuntimeError("broken control channel"))
    )
    guest.device = SimpleNamespace(close=AsyncMock())
    with pytest.raises(ExceptionGroup, match="cleanup failed"):
        await guest.close()
    network.close.assert_awaited_once()
    guest.device.close.assert_awaited_once()


@async_test
async def test_cancel_close_does_not_leave_network_owned(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()

    async def close_network():
        entered.set()
        await release.wait()

    calendar = Calendar(
        0,
        AsyncMock(),
        AsyncMock(),
        participant_roles={1: "kernel", 2: "device", 3: "device"},
    )
    network = SimpleNamespace(
        evidence=AsyncMock(), close=AsyncMock(side_effect=close_network)
    )
    guest = NativeGuest(SimpleNamespace(directory=tmp_path), calendar, network=network)
    task = asyncio.create_task(guest.close())
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert guest._close_task.done()
    await guest.close()
    network.close.assert_awaited_once()


def host_config(tmp_path):
    assets = artifacts(tmp_path)
    manifest = tmp_path / "artifacts.json"
    manifest.write_text(
        json.dumps(
            {
                name: {
                    "path": str(getattr(assets, name).path),
                    "sha256": getattr(assets, name).sha256,
                }
                for name in GuestArtifacts.__dataclass_fields__
            }
        )
    )
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "run_id": "host-fixture",
                "directory": str(tmp_path / "host"),
                "artifact_manifest": str(manifest),
                "world_url": "http://127.0.0.1:1/native-time",
                "world_headers": {},
                "network": {
                    "subnet": "192.168.254.0/30",
                    "ports": [{"protocol": "tcp", "port": 8080}],
                },
                "memory_mb": 1024,
                "bootstrap_timeout_sec": 30,
                "host_lifetime_sec": 0.02,
                "world_deadline_at": None,
                "lifecycle": "evaluation",
                "control_host": "127.0.0.1",
                "gateway_targets": [
                    {
                        "port": 8080,
                        "surface": "product",
                        "upstream": {
                            "url": "http://127.0.0.1:8081",
                            "host_mode": "preserve",
                            "headers": {},
                            "forward_product_host": False,
                        },
                    }
                ],
            }
        )
    )
    config.chmod(0o600)
    return config


def test_host_refuses_exposed_configuration(tmp_path):
    config = host_config(tmp_path)
    config.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        load_config(config)


@pytest.mark.parametrize(
    "address", ["0.0.0.0", "192.168.254.1", "192.168.254.2", "::", "1.1.1.1"]
)
def test_host_refuses_guest_reachable_control_binding(tmp_path, address):
    path = host_config(tmp_path)
    config = json.loads(path.read_text())
    config["control_host"] = address
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="outside the guest gateway"):
        load_config(path)


@async_test
async def test_host_lifetime_closes_private_listeners_without_starting_world(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "lifeworld.time_runtime.host_daemon.prepare_host_resources",
        lambda memory_mb: {"guest_memory_mb": memory_mb, "fixture": True},
    )
    config = host_config(tmp_path)
    await serve(config)
    connection_path = tmp_path / "host/connection.json"
    assert connection_path.stat().st_mode & 0o077 == 0
    connection = json.loads(connection_path.read_text())
    assert connection["token"] != connection["cua_token"]
    assert connection["private_url"].startswith("http://127.0.0.1:")
    closed = json.loads((tmp_path / "host/closed.json").read_text())
    assert closed == {
        "run_id": "host-fixture",
        "reason": "host_lifetime_expired",
        "state": "closed",
    }
    assert not (tmp_path / "host/guest").exists()
    port = int(connection["private_url"].rsplit(":", 1)[1])
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", port)


@async_test
async def test_first_startup_failure_survives_multiple_cleanup_errors(tmp_path, monkeypatch):
    from lifeworld.time_runtime import provider as provider_module
    root = RuntimeError("first World bind rejection")
    current = provider(tmp_path)
    current.world.bind.side_effect = root
    monkeypatch.setattr(GatewayNetwork, "start", AsyncMock())
    monkeypatch.setattr(GatewayNetwork, "evidence", AsyncMock())
    network_close = AsyncMock(side_effect=RuntimeError("network cleanup failed"))
    monkeypatch.setattr(GatewayNetwork, "close", network_close)
    gateway_close = AsyncMock(side_effect=RuntimeError("gateway cleanup failed"))
    monkeypatch.setattr(provider_module, "GatewayRelays", lambda *a: SimpleNamespace(close=gateway_close))
    with pytest.raises(RuntimeError) as caught:
        await current()
    assert caught.value is root
    network_close.assert_awaited_once()
    gateway_close.assert_awaited_once()
    assert len(root.__notes__) == 2


@async_test
async def test_guest_startup_timeout_survives_cached_reaping_failure(tmp_path, monkeypatch):
    from lifeworld.time_runtime import provider as provider_module
    root = TimeoutError("owner initialization reached bootstrap deadline")
    current = provider(tmp_path)
    current.world.bind.return_value = {"epoch_ns": 0, "resolution_ns": 1}
    current.world.settle = AsyncMock()
    current.world.next_event = AsyncMock()
    monkeypatch.setattr(GatewayNetwork, "start", AsyncMock())
    monkeypatch.setattr(GatewayNetwork, "evidence", AsyncMock())
    network_close = AsyncMock()
    monkeypatch.setattr(GatewayNetwork, "close", network_close)
    gateways = SimpleNamespace(prepare_tls=AsyncMock(), start=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(provider_module, "GatewayRelays", lambda *a: gateways)
    guest = SimpleNamespace(start=AsyncMock(side_effect=root), close=AsyncMock(side_effect=RuntimeError("reaping receipt absent")))
    monkeypatch.setattr(provider_module, "NativeGuest", lambda *a, **kw: guest)
    with pytest.raises(TimeoutError) as caught:
        await current()
    assert caught.value is root
    guest.close.assert_awaited_once()
    gateways.close.assert_awaited_once()
    network_close.assert_awaited_once()
    assert "guest cleanup failed" in root.__notes__[0]
