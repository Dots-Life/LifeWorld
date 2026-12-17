"""Rejected callbacks retain their payload and retry only on declared terms."""

from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.plugins.deliveries import retry_delivery
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError


def build(*, ready_at=80, retryable=True):
    world = World(seed=6)
    plugin = Plugin().record(
        "jobs",
        {
            "type": "object",
            "properties": {"at": {"type": "integer"}},
            "required": ["at"],
            "additionalProperties": False,
        },
    )

    @plugin.initialize()
    def initialize(ctx):
        with ctx.transaction() as tx:
            tx.schedule(key="prepare", at_sec=0, handler="prepare")
            return tx.finish()

    @plugin.on_timer("prepare")
    def prepare(ctx, timer):
        with ctx.transaction() as tx:
            tx.records.insert("jobs", "done", {"at": ctx.now_sec})
            if ctx.now_sec < ready_at:
                raise PluginError(
                    "temporarily_unavailable", "暂时无法办理", retryable=retryable
                )
            return tx.finish()

    runtime = install_plugin(world, plugin, package_id="office")
    return world, runtime


def test_retry_and_success_are_separate_commits_and_survive_restore():
    world, runtime = build()
    world.settle_until(0)
    key = runtime.state["pending"][0]["key"]
    assert runtime.state["records"] == {}
    assert runtime.state["delivery_status"][key]["status"] == "retrying"
    assert world.next_event_sec() == 30
    saved = world.snapshot()
    restored, service = build()
    restored.restore(saved)
    restored.settle_until(29)
    assert service.state["records"] == {}
    restored.settle_until(90)
    assert service.state["records"]["jobs"]["done"]["data"] == {"at": 90}
    assert not service.state["pending"]
    assert service.state["processed"][key]
    assert service.state["delivery_status"][key]["status"] == "delivered"
    assert service.state["delivery_status"][key]["attempts"] == 3
    assert restored.kernel.status == "RUNNING"


def test_nonretryable_rejection_waits_for_explicit_recovery():
    world, runtime = build(ready_at=50, retryable=False)
    world.settle_until(0)
    key = runtime.state["pending"][0]["key"]
    world.settle_until(100)
    assert runtime.state["delivery_status"][key]["status"] == "rejected"
    assert runtime.state["delivery_status"][key]["attempts"] == 1
    assert not runtime.state["processed"]
    assert runtime.state["records"] == {}
    assert world.next_event_sec() is None
    retry_delivery(runtime, key)
    world.settle_until(100)
    assert runtime.state["records"]["jobs"]["done"]["data"] == {"at": 100}
    assert runtime.state["delivery_status"][key]["attempts"] == 2
    with pytest.raises(ValueError, match="awaiting explicit recovery"):
        retry_delivery(runtime, key)


def test_repeated_transient_failure_stops_after_bounded_attempts():
    world, runtime = build(ready_at=20000)
    world.settle_until(10000)
    row = next(iter(runtime.state["delivery_status"].values()))
    assert row["attempts"] == 5
    assert row["status"] == "rejected"
    assert len(runtime.state["pending"]) == 1
    assert world.next_event_sec() is None
    assert world.kernel.status == "RUNNING"


def test_restore_rejects_forged_callback_acknowledgement():
    world, runtime = build()
    world.settle_until(0)
    saved = deepcopy(runtime.snapshot())
    key = next(iter(saved["state"]["delivery_status"]))
    saved["state"]["delivery_status"][key]["status"] = "delivered"
    with pytest.raises(ValueError, match="acknowledgement"):
        runtime.restore(saved)
