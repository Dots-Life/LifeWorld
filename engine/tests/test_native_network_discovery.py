from unittest.mock import AsyncMock

import pytest

from lifeworld.time_runtime import network


@pytest.mark.asyncio
async def test_only_discovery_queries_can_retry_a_reaped_timeout(monkeypatch):
    command = AsyncMock(side_effect=[TimeoutError(), b"[]"])
    monkeypatch.setattr(network, "command", command)
    args = ("ip", "-j", "-4", "route", "show", "table", "all")
    assert await network.read_network(*args) == b"[]"
    assert command.await_count == 2
    assert all(call.args == args for call in command.await_args_list)
    with pytest.raises(ValueError, match="discovery"):
        await network.read_network("ip", "netns", "add", "unsafe")
    assert command.await_count == 2


@pytest.mark.asyncio
async def test_persistent_read_failure_and_mutation_errors_are_not_hidden(monkeypatch):
    command = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(network, "command", command)
    with pytest.raises(TimeoutError):
        await network.read_network("ip", "-j", "-4", "address", "show")
    assert command.await_count == 2
    command.reset_mock(side_effect=True)
    command.side_effect = RuntimeError("permission denied")
    with pytest.raises(RuntimeError, match="permission"):
        await network.read_network("ip", "-j", "-4", "address", "show")
    assert command.await_count == 1
