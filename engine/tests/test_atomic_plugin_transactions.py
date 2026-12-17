"""Unpublished state must be indistinguishable from an unattempted request."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Barrier

import pytest

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.plugins.runtime import install_plugin, install_plugins
from worldengine_sdk import Plugin, PluginError


ROW = {
    "type": "object",
    "properties": {"value": {"type": "integer"}},
    "required": ["value"],
    "additionalProperties": False,
}


def test_interrupted_handler_aborts_and_releases_file_lock(tmp_path):
    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    plugin = Plugin().record("jobs", ROW)

    @plugin.command("job.interrupt")
    def interrupt(ctx, request):
        with ctx.transaction() as tx:
            tx.records.insert("jobs", "draft", {"value": 1})
            ctx.files.put("draft.txt", b"Draft")
            raise KeyboardInterrupt()

    runtime = install_plugin(world, plugin, package_id="jobs")
    before = world.snapshot()
    with pytest.raises(KeyboardInterrupt):
        runtime.command("job.interrupt", {}, actor_id="owner")
    assert world.snapshot() == before
    assert not world.bus.in_transaction
    with ThreadPoolExecutor(max_workers=1) as executor:
        assert (
            executor.submit(world.ctx.documents.snapshot).result(timeout=2)
            == before["documents"]
        )


def test_two_customers_competing_for_last_item_receive_one_normal_refusal():
    world = World(seed=42)
    plugin = Plugin().record("stock", ROW)

    @plugin.initialize()
    def opening(ctx):
        with ctx.transaction() as tx:
            tx.records.insert("stock", "last", {"value": 1})
            return tx.finish()

    @plugin.command("stock.take")
    def take(ctx, request):
        with ctx.transaction() as tx:
            stock = tx.records.get("stock", "last")
            if stock.data["value"] == 0:
                raise PluginError("out_of_stock", "库存不足")
            tx.records.update(
                "stock", "last", {"value": 0}, expected_revision=stock.revision
            )
            return tx.finish({"accepted": True})

    runtime = install_plugin(
        world,
        plugin,
        package_id="shop",
    )
    barrier = Barrier(2)

    def purchase(actor):
        barrier.wait(timeout=2)
        try:
            return runtime.command(
                "stock.take", {}, actor_id=actor, idempotency_key="purchase"
            )
        except PluginError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(purchase, ["first", "second"]))
    assert results.count({"accepted": True}) == 1
    assert results.count("out_of_stock") == 1
    assert runtime.state["records"]["stock"]["last"]["data"] == {"value": 0}
    assert len(runtime.state["requests"]) == 1
    assert not world.kernel.faulted


def atomic_package():
    plugin = Plugin().record("jobs", ROW).event("studio.prepared", ROW)

    @plugin.on_timer("finish")
    def finish(ctx, timer):
        with ctx.transaction() as tx:
            tx.records.insert("jobs", "finished", {"value": 1})
            return tx.finish()

    @plugin.command("studio.prepare")
    def prepare(ctx, request):
        with ctx.transaction() as tx:

            def reject(stage):
                if request.payload.get("reject") == stage:
                    raise PluginError("order_refused", "The order cannot be accepted")

            key = ctx.new_id("job")
            tx.records.insert("jobs", key, {"value": 1})
            reject("record")
            number = ctx.random.randint(0, 1000000)
            reject("random")
            tx.schedule(key="finish", at_sec=100, handler="finish")
            reject("timer")
            document = ctx.files.put("receipt.txt", b"Receipt")
            reject("file")
            tx.emit("studio.prepared", {"value": number})
            reject("event")
            return tx.finish({"key": key, "number": number, "document": document})

    @plugin.command("studio.cancel")
    def cancel(ctx, request):
        with ctx.transaction() as tx:
            tx.cancel_timer("finish")
            raise PluginError("cancellation_refused", "Already in production")

    return plugin


@pytest.mark.parametrize("stage", ["record", "random", "timer", "file", "event"])
def test_refusal_discards_records_timers_files_events_and_randomness(tmp_path, stage):
    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    service = install_plugin(world, atomic_package(), package_id="studio")
    before = world.snapshot()

    with pytest.raises(PluginError) as rejected:
        service.command("studio.prepare", {"reject": stage}, actor_id="customer")
    assert rejected.value.code == "order_refused"
    assert world.snapshot() == before
    assert world.ctx.documents.revision == 0

    expected = World(seed=42)
    expected_number = expected.rng.stream("plugin:studio").randint(0, 1000000)
    result = service.command(
        "studio.prepare", {}, actor_id="customer", idempotency_key="order"
    )
    assert result["key"] == "studio:job:1"
    assert result["number"] == expected_number
    assert (
        world.ctx.documents.read(
            result["document"]["document_id"], owner_id="customer", app_id="studio"
        )
        == b"Receipt"
    )
    assert (
        service.command(
            "studio.prepare", {}, actor_id="customer", idempotency_key="order"
        )
        == result
    )
    before_cancel = world.snapshot()
    with pytest.raises(PluginError, match="Already in production"):
        service.command("studio.cancel", {}, actor_id="customer")
    assert world.snapshot() == before_cancel
    world.settle_until(100)
    assert service.state["records"]["jobs"]["finished"]["data"] == {"value": 1}


def test_other_reader_cannot_observe_a_file_before_commit(tmp_path):
    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    plugin = Plugin()
    stored, may_finish, reader_started = Event(), Event(), Event()
    handle = {}

    @plugin.command("files.create")
    def create(ctx, request):
        with ctx.transaction():
            handle.update(ctx.files.put("receipt.txt", b"Uncommitted"))
            stored.set()
            assert may_finish.wait(5)
            raise PluginError("order_refused", "Not accepted")

    service = install_plugin(world, plugin, package_id="files")

    def read():
        reader_started.set()
        return world.ctx.documents.read(
            handle["document_id"], owner_id="customer", app_id="files"
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(service.command, "files.create", {}, actor_id="customer")
        assert stored.wait(5)
        reader = pool.submit(read)
        assert reader_started.wait(5)
        try:
            assert not reader.done()
        finally:
            may_finish.set()
        with pytest.raises(PluginError):
            writer.result(timeout=5)
        with pytest.raises(KeyError):
            reader.result(timeout=5)
    assert not world.kernel.faulted


def test_unrelated_package_is_not_copied(tmp_path, monkeypatch):
    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    active = install_plugin(world, atomic_package(), package_id="active")
    idle = install_plugin(world, Plugin(), package_id="idle")

    def forbidden():
        raise AssertionError("unrelated package checkpoint")

    monkeypatch.setattr(idle, "transaction_checkpoint", forbidden)
    assert (
        active.command("studio.prepare", {}, actor_id="customer")["key"]
        == "active:job:1"
    )


def test_refused_command_does_not_leave_a_delivery_in_another_service(tmp_path):
    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    observer = Plugin().record("received", ROW)

    @observer.on_event("studio.prepared")
    def receive(ctx, event):
        with ctx.transaction() as tx:
            tx.records.insert("received", event.event_id, event.payload)
            return tx.finish()

    source, target = install_plugins(
        world,
        [
            dict(
                plugin=atomic_package(),
                package_id="studio",
                binding={
                    "event_grants": [
                        {
                            "event_type": "studio.prepared",
                            "subscriber_instance_id": "observer",
                            "fields": ["value"],
                        }
                    ],
                },
            ),
            dict(
                plugin=observer,
                package_id="observer",
                binding={
                    "event_subscriptions": {
                        "studio.prepared": {
                            "scope": "package",
                            "source_instance_id": "studio",
                            "where": {},
                            "payload_schema": ROW,
                        }
                    },
                },
            ),
        ],
    )
    before = world.snapshot()
    with pytest.raises(PluginError):
        source.command("studio.prepare", {"reject": "event"}, actor_id="customer")
    assert world.snapshot() == before
    assert target.state["pending"] == []
    source.command("studio.prepare", {}, actor_id="customer")
    assert len(target.state["pending"]) == 1
    world.settle_until(1)
    assert len(target.state["records"]["received"]) == 1


def test_failed_authentication_enrollment_does_not_leave_credentials(tmp_path):
    from lifeworld.personal_devices.service import PersonalDevices

    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    devices = world.ctx.personal_devices = PersonalDevices(
        root=tmp_path / "vault",
        documents=world.ctx.documents,
        clock=world.clock,
    )
    devices.register_user("customer")
    before = devices.snapshot()
    original_files = set((tmp_path / "vault").iterdir())
    plugin = Plugin()

    @plugin.initialize()
    def initialize(ctx):
        with ctx.transaction():
            ctx.authentication.configure(
                app_origin="https://studio.example",
                scopes=["orders"],
                accounts=[
                    {
                        "owner_id": "customer",
                        "account": "customer",
                        "second_factor": True,
                    }
                ],
            )
            raise PluginError("setup_refused", "Incomplete product configuration")

    with pytest.raises(PluginError):
        install_plugin(world, plugin, package_id="studio")
    assert devices.snapshot() == before
    assert set((tmp_path / "vault").iterdir()) == original_files


def test_command_named_initialize_cannot_acquire_enrollment_authority(tmp_path):
    from lifeworld.personal_devices.service import PersonalDevices

    world = World(seed=42)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    world.ctx.personal_devices = PersonalDevices(
        root=tmp_path / "vault", documents=world.ctx.documents, clock=world.clock
    )
    world.ctx.personal_devices.register_user("customer")
    plugin = Plugin()

    @plugin.command("initialize")
    def initialize(ctx, request):
        with ctx.transaction() as tx:
            ctx.authentication.configure(
                app_origin="https://studio.example",
                scopes=["orders"],
                accounts=[
                    dict(owner_id="customer", account="customer", second_factor=True)
                ],
            )
            return tx.finish()

    runtime = install_plugin(world, plugin, package_id="studio")
    before = world.snapshot()
    with pytest.raises(PluginError) as error:
        runtime.command("initialize", {}, actor_id="customer")
    assert error.value.code == "authentication_enrollment_denied"
    assert world.snapshot() == before


@pytest.mark.parametrize("stage", ["handler", "commit_validator"])
def test_refusal_does_not_leave_async_work_for_a_request_that_was_never_accepted(stage):
    from lifeworld.kernel import CommandRejected

    world = World(seed=42)
    plugin = Plugin().record("jobs", ROW)
    rejecting = [True]

    @plugin.command("office.submit")
    def submit(ctx, request):
        with ctx.transaction() as tx:
            key = ctx.new_id("job")
            tx.records.insert("jobs", key, {"value": ctx.random.randint(1, 1000)})
            tx.command("async.request.submit", dict(ref=key, description="资料核对", resolve_at_sec=100,
                resolve_payload={"received": True}, notify_on_resolve=False, notification_text="",
                interrupt=None, depends_on=[]))
            if rejecting[0] and stage == "handler":
                raise PluginError("closed", "受理已截止")
            return tx.finish({"reference": key})

    runtime = install_plugin(world, plugin, package_id="office", binding=dict(
        resources={"async.request.submit": ["async:office:job:*"]}))

    def validate():
        if rejecting[0] and stage == "commit_validator":
            raise CommandRejected("closed", "受理已截止")

    world.kernel.registry.register_commit_validator("office-closing", validate)
    before = world.snapshot()
    with pytest.raises(PluginError) as error:
        runtime.command("office.submit", {}, actor_id="customer", idempotency_key="one")
    assert error.value.code == "closed"
    assert world.snapshot() == before
    assert world.async_queue.all_pending() == []
    rejecting[0] = False
    accepted = runtime.command("office.submit", {}, actor_id="customer", idempotency_key="one")
    assert accepted["reference"] == "office:job:1"
    world.settle_until(100)
    assert world.async_queue.get(accepted["reference"]).status == "resolved"
