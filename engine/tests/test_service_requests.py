"""Committed requests survive lost replies, duplication, rejection and restore."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

import pytest

from lifeworld.authoring.schema import object_schema
from lifeworld.core.world import World
from lifeworld.kernel.incidents import WorldFaultedError
from lifeworld.plugins.runtime import install_plugins
from lifeworld.plugins.service_requests import receive
from worldengine_sdk import Plugin, PluginError

AMOUNT = object_schema({"amount": {"type": "integer", "minimum": 1}}, ("amount",))
BALANCE = object_schema({"balance": {"type": "integer", "minimum": 0}}, ("balance",))
PAYMENT = object_schema(
    {
        "entry_id": {"type": "string"},
        "actor": {"type": "string"},
        "caller": {"type": "string"},
    },
    ("entry_id", "actor", "caller"),
)
EXPORT = dict(kind="command", input_schema=AMOUNT, output_schema=PAYMENT)


def build():
    world = World(seed=71)
    bank = Plugin().record("accounts", BALANCE).record("entries", AMOUNT)

    @bank.initialize()
    def opening(ctx):
        with ctx.transaction() as tx:
            tx.records.insert("accounts", "customer", {"balance": 100})
            return tx.finish()

    @bank.command("bank.pay", input_schema=AMOUNT, output_schema=PAYMENT)
    def pay(ctx, request):
        with ctx.transaction() as tx:
            account = tx.records.get("accounts", request.actor_id)
            amount = request.payload["amount"]
            if account.data["balance"] < amount:
                raise PluginError("insufficient_funds", "余额不足")
            tx.records.update(
                "accounts",
                request.actor_id,
                {"balance": account.data["balance"] - amount},
                expected_revision=account.revision,
            )
            entry_id = ctx.new_id("entry")
            tx.records.insert("entries", entry_id, request.payload)
            return tx.finish(
                dict(
                    entry_id=entry_id,
                    actor=request.actor_id,
                    caller=ctx.caller_instance_id,
                )
            )

    shop = Plugin().record(
        "receipts", object_schema({"status": {"type": "string"}}, ("status",))
    )

    @shop.command("shop.pay")
    def order(ctx, request):
        with ctx.transaction() as tx:
            result = tx.request(
                "payment",
                {"amount": request.payload["amount"]},
                key=request.payload["key"],
                response_handler="payment",
            )
            if request.payload.get("reject"):
                raise PluginError("cancelled", "订单已取消")
            return tx.finish(result)

    @shop.command("shop.inline")
    def inline(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(tx.command("bank.pay", {"amount": 1}, instance_id="bank"))

    @shop.on_response("payment")
    def payment(ctx, response):
        with ctx.transaction() as tx:
            tx.records.insert(
                "receipts", response.request_id, {"status": response.status}
            )
            return tx.finish()

    install_plugins(
        world,
        [
            dict(
                plugin=shop,
                package_id="shop",
                service_requirements={"payment": dict(operation="bank.pay", **EXPORT)},
                binding={
                    "service_bindings": {"payment": "bank"},
                    "resources": {"bank.pay": ["plugin:bank"]},
                },
            ),
            dict(
                plugin=bank,
                package_id="bank",
                service_exports={"bank.pay": EXPORT},
                binding={"service_interfaces": {"shop": {"command": ["bank.pay"]}}},
            ),
        ],
    )
    return world, world.get_system("plugins").instances


def test_sender_receiver_and_response_commit_separately_and_keep_original_identity():
    world, services = build()
    pending = services["shop"].command(
        "shop.pay", {"amount": 10, "key": "order-1"}, actor_id="customer"
    )
    assert pending["status"] == "pending"
    assert (
        services["bank"].state["records"]["accounts"]["customer"]["data"]["balance"]
        == 100
    )
    world.settle_until(0)
    row = services["shop"].state["service_outbox"][pending["request_id"]]
    assert row["status"] == "accepted"
    assert row["result"] == {
        "entry_id": "bank:entry:1",
        "actor": "customer",
        "caller": "shop",
    }
    assert row["submitted_commit_seq"] < row["receiver_commit_seq"]
    assert (
        services["shop"].state["records"]["receipts"][pending["request_id"]]["data"][
            "status"
        ]
        == "accepted"
    )
    assert (
        services["bank"].state["records"]["accounts"]["customer"]["data"]["balance"]
        == 90
    )


def test_lost_reply_restores_receiver_receipt_without_repeating_payment():
    world, services = build()
    result = services["shop"].command(
        "shop.pay", {"amount": 10, "key": "order"}, actor_id="customer"
    )
    request = services["shop"].state["service_outbox"][result["request_id"]]
    receipt = receive(services["shop"], deepcopy(request))
    assert receipt["status"] == "accepted"
    assert request["status"] == "pending"
    saved = world.snapshot()
    recovered, restored = build()
    recovered.restore(saved)
    recovered.settle_until(0)
    recovered.settle_until(1)
    assert len(restored["bank"].state["records"]["entries"]) == 1
    assert (
        restored["bank"].state["records"]["accounts"]["customer"]["data"]["balance"]
        == 90
    )
    assert len(restored["shop"].state["records"]["receipts"]) == 1
    assert len(restored["shop"].state["processed"]) == 1


def test_duplicate_requests_reuse_key_and_changed_payload_is_rejected():
    world, services = build()
    source = services["shop"]
    first = source.command(
        "shop.pay", {"amount": 10, "key": "order"}, actor_id="customer"
    )
    assert (
        source.command("shop.pay", {"amount": 10, "key": "order"}, actor_id="customer")[
            "request_id"
        ]
        == first["request_id"]
    )
    with pytest.raises(PluginError) as error:
        source.command("shop.pay", {"amount": 20, "key": "order"}, actor_id="customer")
    assert error.value.code == "idempotency_conflict"
    world.settle_until(0)
    assert len(services["bank"].state["records"]["entries"]) == 1
    assert (
        source.command("shop.pay", {"amount": 10, "key": "order"}, actor_id="customer")[
            "status"
        ]
        == "accepted"
    )


def test_concurrent_delivery_deduplicates_receiver_and_callback():
    from lifeworld.plugins.service_requests import dispatch

    world, services = build()
    source = services["shop"]
    source.command("shop.pay", {"amount": 10, "key": "order"}, actor_id="customer")
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: dispatch(source), range(2)))
        delivery = deepcopy(source.state["pending"][0])
        list(executor.map(lambda _: source.deliver(delivery), range(2)))
    assert len(services["bank"].state["records"]["entries"]) == 1
    assert len(source.state["records"]["receipts"]) == 1
    assert source.state["pending"] == []


def test_two_dispatchers_with_the_same_stale_row_commit_one_acknowledgement(
    monkeypatch,
):
    from threading import Barrier
    from lifeworld.plugins import service_requests

    world, services = build()
    source = services["shop"]
    pending = source.command(
        "shop.pay", {"amount": 10, "key": "order"}, actor_id="customer"
    )
    gate = Barrier(2)
    original = service_requests.receive

    def concurrent_receive(sender, row):
        gate.wait(timeout=10)
        return original(sender, row)

    monkeypatch.setattr(service_requests, "receive", concurrent_receive)
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: service_requests.dispatch(source), range(2)))
    assert world.kernel.status == "RUNNING"
    assert len(source.state["pending"]) == 1
    commits = world.kernel.event_store.commits()
    assert (
        sum(c["commit_id"] == pending["request_id"] + ":acknowledge" for c in commits)
        == 1
    )
    row = deepcopy(source.state["service_outbox"][pending["request_id"]])
    receipt = original(source, row)
    position = world.kernel.event_store.position
    world.restore(world.snapshot())
    service_requests.acknowledge(source, row, receipt)
    assert world.kernel.event_store.position == position
    source.deliver(deepcopy(source.state["pending"][0]))
    assert len(source.state["records"]["receipts"]) == 1


def test_sender_abort_leaves_no_request_and_receiver_business_refusal_is_durable():
    world, services = build()
    source = services["shop"]
    before = world.snapshot()
    with pytest.raises(PluginError):
        source.command(
            "shop.pay",
            {"amount": 10, "key": "aborted", "reject": True},
            actor_id="customer",
        )
    assert world.snapshot() == before
    pending = source.command(
        "shop.pay", {"amount": 110, "key": "too-much"}, actor_id="customer"
    )
    world.settle_until(0)
    row = source.state["service_outbox"][pending["request_id"]]
    assert row["status"] == "rejected"
    assert row["error"]["code"] == "insufficient_funds"
    assert services["bank"].state["records"].get("entries", {}) == {}
    assert not world.kernel.faulted
    source.command("shop.pay", {"amount": 5, "key": "affordable"}, actor_id="customer")
    world.settle_until(1)
    assert len(services["bank"].state["records"]["entries"]) == 1


def test_revoking_service_grant_before_delivery_rejects_without_business_effect():
    world, services = build()
    pending = services["shop"].command(
        "shop.pay", {"amount": 10, "key": "order"}, actor_id="customer"
    )
    services["bank"].binding["service_interfaces"] = {}
    world.settle_until(0)
    row = services["shop"].state["service_outbox"][pending["request_id"]]
    assert row["error"]["code"] == "service_call_not_authorized"
    assert (
        services["bank"].state["records"]["accounts"]["customer"]["data"]["balance"]
        == 100
    )
    assert not world.kernel.faulted


def test_independent_services_cannot_join_synchronous_command_transaction():
    world, services = build()
    before = world.snapshot()
    with pytest.raises(PluginError) as error:
        services["shop"].command("shop.inline", {}, actor_id="customer")
    assert error.value.code == "independent_service_transaction"
    assert world.snapshot() == before


def test_restored_acknowledgement_requires_matching_provider_receipt():
    world, services = build()
    services["shop"].command(
        "shop.pay", {"amount": 10, "key": "order"}, actor_id="customer"
    )
    world.settle_until(0)
    snapshot = world.snapshot()
    row = next(
        iter(snapshot["systems"]["plugins"]["shop"]["state"]["service_outbox"].values())
    )
    row["result"]["entry_id"] = "invented-payment"
    restored, _ = build()
    with pytest.raises(WorldFaultedError):
        restored.restore(snapshot)
    assert restored.kernel.fault["code"] == "snapshot_restore_failed"
    assert (
        restored.kernel.fault["message"]
        == "Plugin snapshot response disagrees with receiver receipt"
    )


def test_actor_cumulative_budget_survives_two_requests_and_snapshot_restore():
    from lifeworld.actors.operation_guard import OperationGuard
    from lifeworld.authoring.contracts import capability
    from lifeworld.domain.payments import PaymentSystem
    from tests.test_actor_protocol import _budget_constraint

    empty = object_schema({}, ())
    contract = dict(
        kind="command",
        input_schema=AMOUNT,
        output_schema=capability("payment.authorize").output_schema,
    )

    def guarded_world():
        world = World(seed=73)
        world.register_system(PaymentSystem(world.ctx))
        world.get_system("payments").define_account("customer", bank_balance=100)
        billing = Plugin()

        @billing.command(
            "billing.charge",
            input_schema=AMOUNT,
            output_schema=contract["output_schema"],
        )
        def charge(ctx, request):
            with ctx.transaction() as tx:
                return tx.finish(
                    tx.command(
                        "payment.authorize",
                        dict(
                            amount=request.payload["amount"],
                            merchant="shop",
                            ref=request.request_id,
                        ),
                    )
                )

        source = Plugin()

        @source.command("source.queue", input_schema=empty, output_schema=empty)
        def queue(ctx, request):
            with ctx.transaction() as tx:
                tx.request("charge", {"amount": 6}, key="first")
                tx.request("charge", {"amount": 6}, key="second")
                return tx.finish()

        install_plugins(
            world,
            [
                dict(
                    plugin=source,
                    package_id="source",
                    service_requirements={
                        "charge": dict(operation="billing.charge", **contract)
                    },
                    binding={
                        "service_bindings": {"charge": "billing"},
                        "resources": {"billing.charge": ["plugin:billing"]},
                        "actor_grants": [
                            dict(
                                actor_id="customer",
                                policy_id="review-policy",
                                commands=["source.queue"],
                                views=[],
                            )
                        ],
                    },
                ),
                dict(
                    plugin=billing,
                    package_id="billing",
                    service_exports={"billing.charge": contract},
                    binding={
                        "resources": {"payment.authorize": ["payment:customer"]},
                        "service_interfaces": {
                            "source": {"command": ["billing.charge"]}
                        },
                    },
                ),
            ],
        )
        return world

    world = guarded_world()
    limit = _budget_constraint(negotiable=False)
    limit["scope"] = {
        "subject_refs": ["customer"],
        "resource_scope": ["payment:customer"],
    }
    limit["value"]["limit_cents"] = 1000
    source = world.get_system("plugins").instances["source"]
    result = world.kernel.execute_transaction(
        lambda transaction: source.invoke_actor_command(
            "source.queue",
            {},
            actor_id="customer",
            policy_id="review-policy",
            transaction=transaction,
            request_id="decision",
            idempotency_key="decision",
            operation_guard=OperationGuard([limit], "customer"),
        )
    )
    assert result.ok
    restored = guarded_world()
    restored.restore(world.snapshot())
    restored.settle_until(0)
    assert restored.get_system("payments").get_account("customer")["bank_balance"] == 94
    rows = list(
        restored.get_system("plugins")
        .instances["source"]
        .state["service_outbox"]
        .values()
    )
    assert [row["status"] for row in rows] == ["accepted", "rejected"]
    assert rows[1]["error"]["code"] == "actor_operation_denied"
    assert not restored.kernel.faulted
