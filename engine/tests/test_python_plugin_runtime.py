from tests.kernel_replay import replay_domain_tail
from tests.failstop_assertions import assert_failed_world
from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.domain.capacity import CapacitySystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.plugins.runtime import install_plugin
from lifeworld.authoring.schema import object_schema
from worldengine_sdk import Plugin, PluginError


ROW = {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
}
EVENT = {
    "type": "object",
    "properties": {"key": {"type": "string"}},
    "required": ["key"],
    "additionalProperties": False,
}


def capacity_world():
    world = World(seed=83)
    world.register_system(ResourceSystem(world.ctx))
    world.register_system(CapacitySystem(world.ctx))
    world.get_system("capacity").add_resource("room", "store", "room", 2)
    return world


def package():
    plugin = Plugin().record("jobs", ROW).event("studio.job.created", EVENT)

    @plugin.command("studio.create")
    def create(ctx, request):
        with ctx.transaction() as tx:
            first = tx.command(
                "capacity.reserve",
                {"resource_id": "room", "reservation_id": "r1", "quantity": 1},
            )
            tx.records.insert("jobs", first["reservation_id"], {"status": "waiting"})
            tx.command(
                "capacity.reserve",
                {
                    "resource_id": "room",
                    "reservation_id": "r2",
                    "quantity": request.payload["second"],
                },
            )
            tx.emit("studio.job.created", {"key": first["reservation_id"]})
            tx.schedule(
                key="remind",
                at_sec=ctx.now_sec + 10,
                handler="remind",
                payload={"key": first["reservation_id"]},
            )
            return tx.finish({"id": first["reservation_id"]})

    @plugin.on_timer("remind")
    def remind(ctx, timer):
        with ctx.transaction() as tx:
            row = tx.records.get("jobs", timer.payload["key"])
            tx.records.update(
                "jobs", row.key, {"status": "due"}, expected_revision=row.revision
            )
            return tx.finish()

    @plugin.query("studio.read")
    def read(ctx, request):
        return ctx.records.get("jobs", request.payload["key"]).data

    return plugin


def test_dependent_commands_records_timers_and_idempotency():
    world = capacity_world()
    runtime = install_plugin(
        world,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    assert runtime.command(
        "studio.create", {"second": 1}, idempotency_key="create"
    ) == {"id": "r1"}
    assert world.get_system("capacity").available("room") == 0
    assert runtime.query("studio.read", {"key": "r1"}) == {"status": "waiting"}
    assert runtime.command(
        "studio.create", {"second": 1}, idempotency_key="create"
    ) == {"id": "r1"}
    with pytest.raises(PluginError, match="different input"):
        runtime.command("studio.create", {"second": 2}, idempotency_key="create")
    assert len(world.kernel.event_store.commits()) == 1
    world.settle_until(10)
    assert runtime.query("studio.read", {"key": "r1"}) == {"status": "due"}


def test_late_business_rejection_aborts_and_allows_another_request():
    world = capacity_world()
    runtime = install_plugin(
        world,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    before = world.snapshot()
    with pytest.raises(PluginError) as error:
        runtime.command("studio.create", {"second": 2})
    assert error.value.code == "capacity_unavailable"
    assert not world.kernel.faulted
    assert world.snapshot() == before
    assert runtime.command("studio.create", {"second": 1}) == {"id": "r1"}


def test_snapshot_restore_and_commit_tail_replay_preserve_timer():
    world = capacity_world()
    runtime = install_plugin(
        world,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    before = world.snapshot()
    runtime.command("studio.create", {"second": 1})
    snapshot = world.snapshot()
    restored = capacity_world()
    other = install_plugin(
        restored,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    restored.restore(snapshot)
    restored.settle_until(10)
    assert other.query("studio.read", {"key": "r1"}) == {"status": "due"}
    replay = capacity_world()
    replay_runtime = install_plugin(
        replay,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    replay_domain_tail(replay, before, world.kernel.event_store.tail(-1))
    replay.settle_until(10)
    assert replay_runtime.query("studio.read", {"key": "r1"}) == {"status": "due"}


def test_event_delivery_is_committed_later_and_acknowledged_once():
    world = capacity_world()
    plugin = Plugin().record("jobs", ROW)

    @plugin.on_event("CapacityReserved")
    def received(ctx, event):
        with ctx.transaction() as tx:
            tx.records.insert(
                "jobs", event.payload["reservation_id"], {"status": "received"}
            )
            return tx.finish()

    runtime = install_plugin(
        world,
        plugin,
        package_id="observer",
        binding={
            "operator_ref": "store",
            "event_subscriptions": {"CapacityReserved": {"scope": "organization"}},
        },
    )
    assert world.kernel.execute_batch(
        (
            CommandEnvelope(
                "capacity.reserve",
                {"resource_id": "room", "reservation_id": "r1", "quantity": 1},
            ),
        )
    ).ok
    assert runtime.state["records"] == {}
    delivery = deepcopy(runtime.state["pending"][0])
    world.settle_until(1)
    assert runtime.state["records"]["jobs"]["r1"]["data"]["status"] == "received"
    before = world.kernel.event_store.position
    runtime.deliver(delivery)
    assert world.kernel.event_store.position == before


def test_package_exception_aborts_uncommitted_state_and_retains_diagnostic():
    world = capacity_world()
    plugin = Plugin().record("jobs", ROW)

    @plugin.command("broken.create")
    def broken(ctx, request):
        with ctx.transaction() as tx:
            tx.command(
                "capacity.reserve",
                {"resource_id": "room", "reservation_id": "r1", "quantity": 1},
            )
            tx.records.insert("jobs", "r1", {"status": "waiting"})
            raise RuntimeError("wrong business rule")

    runtime = install_plugin(
        world,
        plugin,
        package_id="broken",
        binding={"resources": {"capacity.reserve": ["room"]}},
    )
    with pytest.raises(PluginError):
        runtime.command("broken.create", {})
    assert world.kernel.faulted
    assert_failed_world(world, "wrong business rule")
    assert world.get_system("capacity").available("room") == 2
    assert runtime.state["records"] == {}
    assert runtime.diagnostics[-1]["handler"] == "broken.create"
    assert "wrong business rule" in runtime.diagnostics[-1]["traceback"]


def test_read_only_queries_cannot_mutate_or_schedule():
    world = capacity_world()
    plugin = Plugin()

    @plugin.query("readonly.read")
    def readonly(ctx, request):
        with ctx.transaction():
            pass

    runtime = install_plugin(world, plugin, package_id="readonly")
    with pytest.raises(PluginError) as error:
        runtime.query("readonly.read", {})
    assert error.value.code == "read_only"
    assert not world.kernel.faulted


def test_one_package_can_have_separate_organization_instances():
    world = capacity_world()
    first = install_plugin(
        world,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
        instance_id="east",
    )
    second = install_plugin(
        world,
        package(),
        package_id="studio",
        binding={"resources": {"capacity.reserve": ["room"]}},
        instance_id="west",
    )
    first.command("studio.create", {"second": 1})
    assert "jobs" in first.state["records"]
    assert not second.state["records"]
    with pytest.raises(PluginError, match="instance_id"):
        world.get_system("plugins").query_owner("studio.read")


def test_sdk_random_state_is_restored_by_commit_tail():
    def random_package():
        plugin = Plugin()

        @plugin.command("random.draw")
        def draw(ctx, request):
            with ctx.transaction() as tx:
                return tx.finish({"draw": ctx.random.randint(1, 1000000)})

        return plugin

    world = capacity_world()
    runtime = install_plugin(world, random_package(), package_id="random")
    checkpoint = world.snapshot()
    runtime.command("random.draw", {})
    tail = world.kernel.event_store.tail(-1)
    expected = runtime.command("random.draw", {})
    other = capacity_world()
    recovered = install_plugin(other, random_package(), package_id="random")
    replay_domain_tail(other, checkpoint, tail)
    assert recovered.command("random.draw", {}) == expected


def test_timer_replacement_and_cancellation_survive_tail_replay():
    plugin = Plugin()

    @plugin.on_timer("tick")
    def tick(ctx, timer):
        with ctx.transaction() as tx:
            return tx.finish()

    @plugin.command("timer.change")
    def change(ctx, request):
        with ctx.transaction() as tx:
            tx.schedule(key="tick", at_sec=10, handler="tick")
            tx.schedule(key="tick", at_sec=20, handler="tick", replace=True)
            if request.payload.get("cancel"):
                tx.cancel_timer("tick")
            return tx.finish()

    world = capacity_world()
    runtime = install_plugin(world, plugin, package_id="timer")
    checkpoint = world.snapshot()
    runtime.command("timer.change", {"cancel": True})
    assert world.kernel.scheduler.pending() == ()
    other = capacity_world()
    install_plugin(other, plugin, package_id="timer")
    replay_domain_tail(other, checkpoint, world.kernel.event_store.tail(-1))
    assert other.kernel.scheduler.pending() == ()


def test_sequential_payment_rejection_preserves_account_and_allows_retry():
    from lifeworld.domain.payments import PaymentSystem

    world = World(seed=9)
    world.register_system(PaymentSystem(world.ctx))
    world.get_system("payments").define_account("buyer", bank_balance=100)
    plugin = Plugin()

    @plugin.command("merchant.pay")
    def pay(ctx, request):
        with ctx.transaction() as tx:
            tx.command(
                "payment.authorize",
                {"amount": 60, "merchant": "merchant", "ref": "one"},
            )
            tx.command(
                "payment.authorize",
                {
                    "amount": request.payload["second"],
                    "merchant": "merchant",
                    "ref": "two",
                },
            )
            return tx.finish({"paid": True})

    runtime = install_plugin(
        world,
        plugin,
        package_id="merchant",
        binding={"resources": {"payment.authorize": ["payment:buyer"]}},
    )
    before = world.snapshot()
    with pytest.raises(PluginError) as error:
        runtime.command(
            "merchant.pay", {"second": 60}, actor_id="buyer", idempotency_key="pay"
        )
    assert error.value.code == "insufficient_funds"
    assert not world.kernel.faulted
    assert world.snapshot() == before
    assert runtime.command(
        "merchant.pay", {"second": 40}, actor_id="buyer", idempotency_key="pay"
    ) == {"paid": True}
    assert world.get_system("payments").get_account("buyer")["bank_balance"] == 0


def test_package_binding_scopes_provider_queries_and_payment_limits():
    from lifeworld.domain.organizations import OrganizationSystem
    from lifeworld.domain.payments import PaymentSystem

    world = World(seed=90)
    world.register_system(OrganizationSystem(world.ctx))
    world.register_system(PaymentSystem(world.ctx))
    world.get_system("organizations").add("org-a", "甲店", "shop")
    world.get_system("organizations").add("org-b", "乙店", "shop")
    world.get_system("payments").define_account("buyer", bank_balance=100)
    plugin = Plugin()

    from lifeworld.authoring.contracts import capability

    @plugin.view(
        "merchant.stores",
        source_name="甲店",
        output_schema=capability("organization.search").output_schema,
    )
    def stores(ctx, request):
        return ctx.query("organization.search", {}, resource_ref="organization:org-a")

    @plugin.command("merchant.purchase")
    def purchase(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(
                tx.command(
                    "payment.authorize",
                    {"amount": 30, "merchant": "甲店", "ref": "scoped-order"},
                )
            )

    runtime = install_plugin(
        world,
        plugin,
        package_id="merchant",
        binding={
            "mode": "provider_portal",
            "operator_ref": "org-a",
            "app_id": "buyer-app",
            "resources": {
                "organization.search": ["organization:org-a"],
                "payment.authorize": ["payment:buyer"],
            },
            "command_constraints": {"payment.authorize": {"max_amount": 20}},
        },
    )
    assert [
        row["organization_id"]
        for row in runtime.query("merchant.stores", {}, actor_id="buyer")["results"]
    ] == ["org-a"]
    with pytest.raises(PluginError) as error:
        runtime.command("merchant.purchase", {}, actor_id="buyer")
    assert error.value.code == "payment_limit_exceeded"
    assert world.get_system("payments").get_account("buyer")["bank_balance"] == 100
    from lifeworld.plugins.port import PluginPort

    world.ctx.current_user = "buyer"
    port = PluginPort(world.ctx, "buyer-app")
    with pytest.raises(PluginError, match="signed-in"):
        port.query("merchant", "merchant.stores", {}, actor_id="someone-else")
    with pytest.raises(PluginError) as error:
        PluginPort(world.ctx, "foreign-app").query("merchant", "merchant.stores", {})
    assert error.value.code == "app_binding_mismatch"


def test_two_independent_packages_compose_requests_with_separate_commits():
    world = capacity_world()
    supplier = Plugin().record("holds", ROW)
    reference = object_schema({"ref": {"type": "string"}}, ("ref",))

    @supplier.command("supplier.hold", input_schema=reference, output_schema=reference)
    def hold(ctx, request):
        with ctx.transaction() as tx:
            held = tx.command(
                "capacity.reserve",
                {
                    "resource_id": "room",
                    "reservation_id": request.payload["ref"],
                    "quantity": 1,
                },
            )
            tx.records.insert("holds", held["reservation_id"], {"status": "held"})
            return tx.finish({"ref": held["reservation_id"]})

    @supplier.query("supplier.read", input_schema=reference, output_schema=ROW)
    def read(ctx, request):
        return ctx.records.get("holds", request.payload["ref"]).data

    retailer = Plugin().record("orders", ROW)

    @retailer.command("retailer.order")
    def order(ctx, request):
        if request.payload.get("reject"):
            raise PluginError("order_refused", "Customer rejected the quote")
        with ctx.transaction() as tx:
            held = tx.request(
                "supplier.hold",
                {"ref": request.payload["ref"]},
                key=request.payload["ref"],
                response_handler="held",
            )
            tx.records.insert(
                "orders",
                request.payload["ref"],
                {"status": "pending"},
            )
            return tx.finish(held)

    @retailer.on_response("held")
    def held(ctx, response):
        with ctx.transaction() as tx:
            status = (
                ctx.query(
                    "supplier.read",
                    response.result,
                    instance_id=ctx.service_instance("supplier.read"),
                )["status"]
                if response.status == "accepted"
                else "rejected"
            )
            tx.records.update("orders", response.key, {"status": status})
            return tx.finish()

    exports = {
        "supplier.hold": dict(
            kind="command", input_schema=reference, output_schema=reference
        ),
        "supplier.read": dict(kind="query", input_schema=reference, output_schema=ROW),
    }
    supply_runtime = install_plugin(
        world,
        supplier,
        package_id="supplier",
        binding={
            "resources": {"capacity.reserve": ["room"]},
            "service_interfaces": {
                "retailer": {"command": ["supplier.hold"], "query": ["supplier.read"]}
            },
        },
        service_exports=exports,
    )
    retail_runtime = install_plugin(
        world,
        retailer,
        package_id="retailer",
        binding={
            "resources": {
                "supplier.hold": ["plugin:supplier"],
                "supplier.read": ["plugin:supplier"],
            },
            "service_bindings": {name: "supplier" for name in exports},
        },
        service_requirements={
            name: dict(operation=name, **contract) for name, contract in exports.items()
        },
    )
    before = world.snapshot()
    with pytest.raises(PluginError) as error:
        retail_runtime.command("retailer.order", {"ref": "order-1", "reject": True})
    assert error.value.code == "order_refused"
    assert world.snapshot() == before
    assert (
        retail_runtime.command("retailer.order", {"ref": "order-1"})["status"]
        == "pending"
    )
    assert world.get_system("capacity").available("room") == 2
    world.settle_until(0)
    assert world.get_system("capacity").available("room") == 1
    assert (
        supply_runtime.state["records"]["holds"]["order-1"]["data"]["status"] == "held"
    )
    assert (
        retail_runtime.state["records"]["orders"]["order-1"]["data"]["status"] == "held"
    )
