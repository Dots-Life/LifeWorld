import json
import pytest

from lifeworld.core.events import Event
from lifeworld.core.world import World
from lifeworld.kernel import CommandEnvelope, CommandRejected, WorldFaultedError
from tests.test_event_journal_scaling import _register_tick
from tests.test_kernel_v3 import FailingReducer, execute
from tests.failstop_assertions import assert_failed_world


def test_failure_keeps_complete_committed_and_attempted_journals(tmp_path):
    world = World(seed=23)
    world.kernel.incidents.directory = tmp_path
    _register_tick(world)
    world.publish_external_event(
        Event("JournalTick", {"value": 1}, source="system:journal_test")
    )
    before = world.kernel.event_store.snapshot()
    reducer = world.register_system(FailingReducer(world.ctx))
    result = execute(world, "failure.trigger", {}, ref="failure:1")
    assert result.error_code == "service_unavailable" and reducer.value == 0
    assert_failed_world(world, "injected reducer failure")
    incident = world.kernel.incidents.latest
    saved = json.loads((tmp_path / (incident["incident_id"] + ".json")).read_text())
    assert saved["committed_journal"] == before
    assert saved["staged_events"][-1]["type"] == "FailAfterMutation"
    assert saved["commands"][0]["kind"] == "failure.trigger"
    assert "injected reducer failure" in saved["traceback"]
    assert world.kernel.event_store.snapshot() == before


def test_catching_late_command_rejection_cannot_commit_partial_success():
    from tests.test_python_plugin_runtime import capacity_world

    world = capacity_world()

    def run(tx):
        tx.command(
            CommandEnvelope(
                "capacity.reserve",
                {"resource_id": "room", "reservation_id": "one", "quantity": 1},
            )
        )
        try:
            tx.command(
                CommandEnvelope(
                    "capacity.reserve",
                    {"resource_id": "room", "reservation_id": "two", "quantity": 2},
                )
            )
        except CommandRejected:
            pass
        return {"success": True}

    result = world.kernel.execute_transaction(run)
    assert not result.ok
    assert result.error_code == "capacity_unavailable"
    assert not world.kernel.faulted
    assert world.get_system("capacity").available("room") == 2
    assert world.kernel.event_store.events() == ()


def test_clean_business_refusal_needs_no_restore_and_world_remains_usable():
    world = World(seed=4)

    def reject(tx):
        raise CommandRejected("quote_expired", "Request a new quote")

    before = world.snapshot()
    result = world.kernel.execute_transaction(reject)
    assert result.error_code == "quote_expired"
    assert not world.kernel.faulted and world.snapshot() == before


def test_committed_mutation_is_not_undone_when_projection_fails():
    world = World(seed=4)
    _register_tick(world)

    def broken(_events):
        raise RuntimeError("broken projection")

    world.kernel.projections.on_committed_events = broken
    with pytest.raises(WorldFaultedError):
        world.publish_external_event(
            Event("JournalTick", {"value": 2}, source="system:journal_test")
        )
    assert world.kernel.event_store.events()[0]["payload"] == {"value": 2}
    assert_failed_world(world, "broken projection")


def test_successful_transaction_does_not_snapshot_unrelated_world_owners(monkeypatch):
    from tests.test_python_plugin_runtime import capacity_world

    world = capacity_world()
    unrelated = world.register_system(FailingReducer(world.ctx))

    def forbidden():
        raise AssertionError("transaction attempted an owner snapshot")

    monkeypatch.setattr(unrelated, "snapshot", forbidden)
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                "capacity.reserve",
                {"resource_id": "room", "reservation_id": "one", "quantity": 1},
            ),
        )
    )
    assert result.ok


def test_diagnostic_disk_failure_cannot_clear_world_fault(tmp_path, monkeypatch):
    from lifeworld.core import storage

    world = World(seed=23)
    world.kernel.incidents.directory = tmp_path
    world.register_system(FailingReducer(world.ctx))

    def full_disk(*args):
        raise OSError("test disk full")

    monkeypatch.setattr(storage, "save_json", full_disk)
    assert not execute(world, "failure.trigger", {}).ok
    assert_failed_world(world, "injected reducer failure")
    assert "test disk full" in world.kernel.incidents.latest["diagnostic_write_error"]


def test_file_write_followed_by_rejection_aborts_handles_and_keeps_world_usable(
    tmp_path,
):
    from lifeworld.apps.document_store import ScopedDocumentStore
    from lifeworld.plugins.runtime import install_plugin
    from worldengine_sdk import Plugin, PluginError

    world = World(seed=3)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "documents")
    plugin = Plugin()

    @plugin.command("files.write")
    def write(ctx, request):
        with ctx.transaction():
            ctx.files.put("diagnostic.txt", b"failed scene")
            raise PluginError("late_rejection", "after file write")

    runtime = install_plugin(world, plugin, package_id="files")
    before = world.snapshot()
    with pytest.raises(PluginError) as failure:
        runtime.command("files.write", {}, actor_id="resident")
    assert failure.value.code == "late_rejection"
    assert not world.kernel.faulted
    assert world.snapshot() == before
    assert any(
        p.read_bytes() == b"failed scene"
        for p in world.ctx.documents.blob_root.iterdir()
    )
