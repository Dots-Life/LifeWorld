"""Owner-exported signals and two-sided package routes are preflighted and durable."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy

import pytest

from lifeworld.core.world import World
from lifeworld.domain.capacity import CapacitySystem
from lifeworld.domain.resources import ResourceSystem
from lifeworld.kernel import CommandEnvelope
from lifeworld.plugins.runtime import install_plugin, install_plugins
from worldengine_sdk import Plugin, PluginError


def schema(properties):
    return dict(
        type="object",
        properties=properties,
        required=list(properties),
        additionalProperties=False,
    )


TEXT = {"type": "string"}
RECEIVED = schema(
    {
        "event": TEXT,
        "payload": {"type": "object", "additionalProperties": True},
        "producer_instance_id": TEXT,
        "actor": TEXT,
    }
)
SIGNAL = schema({"job": TEXT, "internal_note": TEXT})
EVENT = "office.job.ready"


def world():
    result = World(seed=7)
    result.ctx.current_user = "resident"
    result.register_system(ResourceSystem(result.ctx))
    pool = result.register_system(CapacitySystem(result.ctx))
    for resource, owner in (("room-a", "office-a"), ("room-b", "office-b")):
        pool.add_resource(resource, owner, "room", 4)
    return result


def recorder(event_type):
    plugin = Plugin().record("received", RECEIVED)

    @plugin.on_event(event_type)
    def receive(ctx, event):
        with ctx.transaction() as tx:
            tx.records.insert(
                "received",
                event.event_id,
                dict(
                    event=event.type,
                    payload=event.payload,
                    producer_instance_id=event.producer_instance_id,
                    actor=ctx.actor_id,
                ),
            )
            return tx.finish()

    return plugin


def reserve(current, resource="room-a", ref="booking"):
    result = current.kernel.execute_batch(
        (
            CommandEnvelope(
                "capacity.reserve",
                {
                    "resource_id": resource,
                    "reservation_id": ref,
                    "quantity": 1,
                },
            ),
        )
    )
    assert result.ok, result


def records(runtime):
    return [
        row["data"] for row in runtime.state["records"].get("received", {}).values()
    ]


def publisher(*, initialize=False):
    plugin = Plugin().event(EVENT, SIGNAL)

    @plugin.command("office.publish")
    def publish(ctx, request):
        with ctx.transaction() as tx:
            tx.emit(EVENT, request.payload)
            return tx.finish()

    if initialize:

        @plugin.initialize()
        def start(ctx):
            with ctx.transaction() as tx:
                tx.emit(
                    EVENT, {"job": "startup", "internal_note": "private startup note"}
                )
                return tx.finish()

    return plugin


def descriptors(*, initialize=False):
    return [
        dict(
            plugin=publisher(initialize=initialize),
            package_id="office",
            instance_id="source",
            binding={
                "event_grants": [
                    {
                        "event_type": EVENT,
                        "subscriber_instance_id": "receiver",
                        "fields": ["job"],
                    }
                ]
            },
        ),
        dict(
            plugin=recorder(EVENT),
            package_id="receiver",
            binding={
                "event_subscriptions": {
                    EVENT: {"scope": "package", "source_instance_id": "source"}
                },
            },
        ),
    ]


def test_organization_scope_filters_before_queue_and_background_actor_does_not_follow_login():
    current = world()
    runtime = install_plugin(
        current,
        recorder("CapacityReserved"),
        package_id="office-a",
        binding={
            "operator_ref": "office-a",
            "event_subscriptions": {"CapacityReserved": {"scope": "organization"}},
        },
    )
    reserve(current, "room-b")
    assert not runtime.state["pending"] and not runtime.state["processed"]
    reserve(current)
    assert len(runtime.state["pending"]) == 1
    current.ctx.current_user = "another-resident"
    current.sync()
    assert records(runtime) == [
        {
            "event": "CapacityReserved",
            "payload": {
                "resource_id": "room-a",
                "reservation_id": "booking",
                "quantity": 1,
                "owner_ref": "office-a",
            },
            "producer_instance_id": "",
            "actor": "office-a",
        }
    ]
    assert len(runtime.state["processed"]) == 1


@pytest.mark.parametrize(
    "event,rule,binding",
    [
        ("AsyncActionChanged", {"scope": "subject"}, {"actor_id": "resident"}),
        ("PluginStateUpdated", {"scope": "public"}, {}),
        ("CapacityReserved", {"scope": "public"}, {}),
        ("CapacityReserved", {"scope": "organization"}, {}),
        ("CapacityReserved", {"scope": "organization"}, {"operator_ref": "*"}),
        ("UnregisteredBusinessEvent", {"scope": "public"}, {}),
        ("WeatherChanged", {"scope": "public", "source_instance_id": "forged"}, {}),
        (
            "WeatherChanged",
            {"scope": "public", "where": {"causal_graph_ref": ["secret"]}},
            {},
        ),
        ("WeatherChanged", {"scope": "public", "where": {"area": []}}, {}),
        ("WeatherChanged", {"scope": "all"}, {}),
    ],
)
def test_unexported_or_invalid_subscriptions_fail_before_installation(
    event, rule, binding
):
    current = world()
    before = deepcopy(current.snapshot())
    contracts = current.event_contracts.catalog()
    with pytest.raises(PluginError) as exc:
        install_plugin(
            current,
            recorder(event),
            package_id="invalid",
            binding={**binding, "event_subscriptions": {event: rule}},
        )
    assert exc.value.code == "invalid_event_subscription"
    assert not current.ctx.has_system("plugins")
    assert (
        current.snapshot() == before and current.event_contracts.catalog() == contracts
    )


def test_declaring_a_handler_alone_does_not_grant_global_delivery():
    current = world()
    with pytest.raises(PluginError, match="exactly bind"):
        install_plugin(current, recorder("WeatherChanged"), package_id="observer")
    assert not current.ctx.has_system("plugins")


def test_public_signal_projection_filters_area_and_omits_engine_metadata():
    from lifeworld.core.events import Event, CATEGORY_SYSTEM

    current = world()
    runtime = install_plugin(
        current,
        recorder("TrafficChanged"),
        package_id="transport-reader",
        binding={
            "event_subscriptions": {
                "TrafficChanged": {"scope": "public", "where": {"area": ["district-a"]}}
            },
        },
    )
    for area in ("district-b", "district-a"):
        current.publish_external_event(
            Event(
                "TrafficChanged",
                {
                    "area": area,
                    "congestion": 0.5,
                    "cause": "commute",
                    "metadata": {"private_debug": "hidden"},
                },
                "system:traffic",
                CATEGORY_SYSTEM,
            )
        )
    assert len(runtime.state["pending"]) == 1
    assert "metadata" not in runtime.state["pending"][0]["payload"]["payload"]
    current.sync()
    assert records(runtime)[0]["payload"] == {
        "area": "district-a",
        "congestion": 0.5,
        "cause": "commute",
    }
    assert records(runtime)[0]["actor"] == "plugin:transport-reader"


@pytest.mark.parametrize("reverse", [False, True])
def test_forward_package_subscription_is_order_independent_and_hides_ungranted_fields(
    reverse,
):
    current = world()
    rows = descriptors(initialize=True)
    if reverse:
        rows.reverse()
    install_plugins(current, rows)
    receiver = current.get_system("plugins").instances["receiver"]
    assert len(receiver.state["pending"]) == 1
    current.sync()
    assert records(receiver) == [
        {
            "event": EVENT,
            "payload": {"job": "startup"},
            "producer_instance_id": "source",
            "actor": "plugin:receiver",
        }
    ]
    report = current.get_system("plugins").event_route_report()
    assert report[0]["fields"] == ["job"] and report[0]["target"] == "source"


@pytest.mark.parametrize(
    "change",
    [
        "missing_grant",
        "unknown_publisher",
        "unknown_subscriber",
        "unowned_event",
        "hidden_field",
        "duplicate_grant",
        "unused_grant",
        "missing_subscription",
    ],
)
def test_invalid_cross_package_graph_leaves_no_partial_instances_or_event_schema(
    change,
):
    current = world()
    rows = descriptors()
    source, target = rows
    grant = source["binding"]["event_grants"][0]
    if change == "missing_grant":
        source["binding"]["event_grants"] = []
    elif change == "unknown_publisher":
        target["binding"]["event_subscriptions"][EVENT]["source_instance_id"] = (
            "missing"
        )
    elif change == "unknown_subscriber":
        grant["subscriber_instance_id"] = "missing"
    elif change == "unowned_event":
        grant["event_type"] = "CapacityReserved"
    elif change == "hidden_field":
        grant["fields"] = ["not_declared"]
    elif change == "duplicate_grant":
        source["binding"]["event_grants"].append(deepcopy(grant))
    elif change == "unused_grant":
        rows.append(dict(plugin=Plugin(), package_id="uninvolved"))
        grant["subscriber_instance_id"] = "uninvolved"
    else:
        target["binding"]["event_subscriptions"] = {}
    before = deepcopy(current.snapshot())
    with pytest.raises(PluginError):
        install_plugins(current, rows)
    assert current.snapshot() == before
    assert not current.ctx.has_system("plugins")
    assert EVENT not in {c.event_type for c in current.event_contracts.catalog()}


def test_same_package_different_instance_requires_a_separate_publisher_grant():
    current = world()
    rows = descriptors()
    # A third instance may define the same event schema but cannot impersonate source.
    rows.append(dict(plugin=publisher(), package_id="office", instance_id="unrelated"))
    install_plugins(current, rows)
    host = current.get_system("plugins")
    host.instances["unrelated"].command(
        "office.publish", {"job": "foreign", "internal_note": "private"}
    )
    assert not host.instances["receiver"].state["pending"]
    host.instances["source"].command(
        "office.publish", {"job": "owned", "internal_note": "private"}
    )
    current.sync()
    assert [row["payload"] for row in records(host.instances["receiver"])] == [
        {"job": "owned"}
    ]


def test_replay_preserves_scoped_pending_delivery_and_acknowledges_it_once():
    current = world()
    install_plugins(current, descriptors())
    host = current.get_system("plugins")
    before, offset = deepcopy(current.snapshot()), current.kernel.event_store.position
    host.instances["source"].command(
        "office.publish", {"job": "owned", "internal_note": "private"}
    )
    cut = current.kernel.event_store.tail(offset)
    receiver = host.instances["receiver"]
    assert len(receiver.state["pending"]) == 1
    restored = world()
    install_plugins(restored, descriptors())
    replay_domain_tail(restored, before, cut)
    restored_receiver = restored.get_system("plugins").instances["receiver"]
    assert restored_receiver.snapshot() == receiver.snapshot()
    current.sync()
    restored.sync()
    # These are independent executions after the same cut. Each record must
    # name its own committed transaction, while the delivered data is identical.
    from lifeworld.plugins.record_commits import validate_committed
    validate_committed(receiver)
    validate_committed(restored_receiver)
    assert records(restored_receiver) == records(receiver)
    replayed = world()
    install_plugins(replayed, descriptors())
    replay_domain_tail(replayed, before, current.kernel.event_store.tail(offset))
    assert replayed.get_system("plugins").instances["receiver"].snapshot() == receiver.snapshot()
    position = restored.kernel.event_store.position
    restored.sync()
    assert restored.kernel.event_store.position == position


def test_old_raw_pending_event_snapshot_is_rejected_explicitly():
    current = world()
    install_plugins(current, descriptors(initialize=True))
    runtime = current.get_system("plugins").instances["receiver"]
    snapshot = runtime.snapshot()
    snapshot["state"]["pending"][0]["payload"].pop("producer_instance_id")
    before = runtime.snapshot()
    with pytest.raises(ValueError, match="current scoped event"):
        runtime.restore(snapshot)
    assert runtime.snapshot() == before


def test_private_self_subscription_requires_no_cross_instance_export():
    current = world()
    plugin = publisher(initialize=True)
    captured = recorder(EVENT)
    plugin.events = captured.events
    plugin.records = captured.records
    runtime = install_plugin(
        current,
        plugin,
        package_id="self",
        binding={
            "event_subscriptions": {
                EVENT: {"scope": "package", "source_instance_id": "self"}
            },
        },
    )
    current.sync()
    assert records(runtime)[0]["payload"] == {
        "job": "startup",
        "internal_note": "private startup note",
    }


def test_app_and_subject_scopes_receive_only_their_own_completed_actions():
    from lifeworld.core.async_actions import PendingAction

    current = world()
    subscriptions = [
        dict(
            plugin=recorder("AsyncActionResolved"),
            package_id="observer",
            instance_id="person-a",
            binding={
                "actor_id": "person-a",
                "event_subscriptions": {"AsyncActionResolved": {"scope": "subject"}},
            },
        ),
        dict(
            plugin=recorder("AsyncActionResolved"),
            package_id="observer",
            instance_id="person-b",
            binding={
                "actor_id": "person-b",
                "event_subscriptions": {"AsyncActionResolved": {"scope": "subject"}},
            },
        ),
        dict(
            plugin=recorder("AsyncActionResolved"),
            package_id="observer",
            instance_id="app-a",
            binding={
                "app_id": "office",
                "event_subscriptions": {"AsyncActionResolved": {"scope": "app"}},
            },
        ),
    ]
    a, b, app = install_plugins(current, subscriptions)
    for ref, user, source in (
        ("a", "person-a", "office"),
        ("b", "person-b", "office"),
        ("c", "person-a", "other-office"),
    ):
        current.async_queue.submit(
            PendingAction(
                ref=ref,
                app_id=source,
                user_ref=user,
                description="申请审核",
                submitted_at_sec=0,
                resolve_at_sec=10,
                resolve_payload={"status": "approved"},
                notify_on_resolve=False,
            )
        )
    assert all(not runtime.state["pending"] for runtime in (a, b, app))
    current.ctx.current_user = "unrelated-person"
    current.settle_until(10)
    assert [row["payload"]["ref"] for row in records(a)] == ["a", "c"]
    assert [row["payload"]["ref"] for row in records(b)] == ["b"]
    assert [row["payload"]["ref"] for row in records(app)] == ["a", "b"]
    assert all(row["actor"] == "person-a" for row in records(a))
    assert all(row["actor"] == "plugin:app-a" for row in records(app))


def test_retired_payment_event_cannot_be_subscribed():
    current = world()
    before = current.snapshot()
    with pytest.raises(PluginError) as error:
        install_plugin(
            current,
            recorder("PaymentInstructionFinished"),
            package_id="foreign",
            binding={
                "app_id": "foreign",
                "event_subscriptions": {"PaymentInstructionFinished": {"scope": "app"}},
            },
        )
    assert error.value.code == "invalid_event_subscription"
    assert current.snapshot() == before


def test_bad_addition_preserves_existing_routes_records_and_event_catalog():
    current = world()
    runtime = install_plugin(
        current,
        recorder("CapacityReserved"),
        package_id="office-a",
        binding={
            "operator_ref": "office-a",
            "event_subscriptions": {"CapacityReserved": {"scope": "organization"}},
        },
    )
    reserve(current)
    host = current.get_system("plugins")
    before, routes, catalog = (
        deepcopy(current.snapshot()),
        host.event_route_report(),
        current.event_contracts.catalog(),
    )
    rows = descriptors()
    rows[1]["binding"]["event_subscriptions"] = {}
    with pytest.raises(PluginError):
        install_plugins(current, rows)
    assert current.snapshot() == before
    assert (
        host.event_route_report() == routes
        and current.event_contracts.catalog() == catalog
    )
    current.sync()
    assert len(records(runtime)) == 1


def test_capacity_owner_rejects_routing_that_disagrees_with_the_resource():
    from lifeworld.core.events import Event, CATEGORY_SYSTEM
    from lifeworld.kernel import WorldFaultedError

    current = world()
    runtime = install_plugin(
        current,
        recorder("CapacityReserved"),
        package_id="office-b",
        binding={
            "operator_ref": "office-b",
            "event_subscriptions": {"CapacityReserved": {"scope": "organization"}},
        },
    )
    with pytest.raises(WorldFaultedError):
        current.publish_external_event(
            Event(
                "CapacityReserved",
                {
                    "resource_id": "room-a",
                    "reservation_id": "forged",
                    "quantity": 1,
                    "owner_ref": "office-b",
                },
                "system:capacity",
                CATEGORY_SYSTEM,
            )
        )
    assert not runtime.state["pending"]
    assert current.get_system("capacity").available("room-a") == 4


@pytest.mark.parametrize(
    "rule",
    [
        {"scope": []},
        {"scope": "public", "where": {"congestion": [True]}},
        {"scope": "public", "where": {"area": [42]}},
    ],
)
def test_subscriptions_reject_untyped_scopes_and_filter_values(rule):
    current = world()
    with pytest.raises(PluginError) as exc:
        install_plugin(
            current,
            recorder("TrafficChanged"),
            package_id="bad",
            binding={"event_subscriptions": {"TrafficChanged": rule}},
        )
    assert exc.value.code == "invalid_event_subscription"
    assert not current.ctx.has_system("plugins")


def test_capacity_signal_uses_resource_owner_instead_of_requesting_organization():
    current = world()
    runtimes = [
        install_plugin(
            current,
            recorder("CapacityReserved"),
            package_id=owner,
            binding={
                "operator_ref": owner,
                "event_subscriptions": {"CapacityReserved": {"scope": "organization"}},
            },
        )
        for owner in ("office-a", "office-b")
    ]
    result = current.kernel.execute_batch((CommandEnvelope(
        "capacity.reserve",
        {"resource_id": "room-a", "reservation_id": "request-by-b", "quantity": 1},
        actor_ref="office-b",
    ),))
    assert result.ok, result
    current.sync()
    assert records(runtimes[0])[0]["payload"] == {
        "resource_id": "room-a",
        "reservation_id": "request-by-b",
        "quantity": 1,
        "owner_ref": "office-a",
    }
    assert not records(runtimes[1])


@pytest.mark.parametrize(
    "binding, expected",
    [
        ({}, "plugin:office"),
        ({"operator_ref": "office-a"}, "office-a"),
        ({"actor_id": "fixed-resident", "operator_ref": "office-a"}, "fixed-resident"),
    ],
)
def test_initializer_and_timer_use_same_explicit_background_identity(binding, expected):
    current = world()
    plugin = Plugin().record("identity", schema({"actor": TEXT}))

    @plugin.initialize()
    def start(ctx):
        with ctx.transaction() as tx:
            tx.records.insert("identity", "initial", {"actor": ctx.actor_id})
            tx.schedule(key="follow-up", at_sec=1, handler="follow-up")
            return tx.finish()

    @plugin.on_timer("follow-up")
    def follow_up(ctx, timer):
        with ctx.transaction() as tx:
            tx.records.insert("identity", "timer", {"actor": ctx.actor_id})
            return tx.finish()

    runtime = install_plugin(current, plugin, package_id="office", binding=binding)
    current.ctx.current_user = "another-resident"
    current.settle_until(1)
    assert {
        key: row["data"]["actor"]
        for key, row in runtime.state["records"]["identity"].items()
    } == {"initial": expected, "timer": expected}


def test_subscriber_declares_its_accepted_payload_without_global_business_schema():
    current = world()
    source = dict(
        plugin=publisher(),
        package_id="office",
        instance_id="office-a",
        binding={
            "event_grants": [
                {
                    "event_type": EVENT,
                    "subscriber_instance_id": "office-b",
                    "fields": ["job"],
                }
            ]
        },
    )
    target = dict(
        plugin=recorder(EVENT),
        package_id="reviewer",
        instance_id="office-b",
        binding={
            "event_subscriptions": {
                EVENT: {
                    "scope": "package",
                    "source_instance_id": "office-a",
                    "payload_schema": schema({"job": TEXT}),
                }
            }
        },
    )
    runtimes = install_plugins(current, [source, target])
    runtimes[0].command(
        "office.publish", {"job": "original-job", "internal_note": "not shared"}
    )
    current.settle_until(0)
    assert records(runtimes[1])[0]["payload"] == {"job": "original-job"}
    assert current.get_system("plugins").event_route_report()[0][
        "payload_schema"
    ] == schema({"job": TEXT})


def test_incompatible_subscriber_is_rejected_before_any_package_is_installed():
    current = world()
    before = deepcopy(current.snapshot())
    source = dict(
        plugin=publisher(),
        package_id="office",
        instance_id="office-a",
        binding={
            "event_grants": [
                {
                    "event_type": EVENT,
                    "subscriber_instance_id": "office-b",
                    "fields": ["job"],
                }
            ]
        },
    )
    target = dict(
        plugin=recorder(EVENT),
        package_id="reviewer",
        instance_id="office-b",
        binding={
            "event_subscriptions": {
                EVENT: {
                    "scope": "package",
                    "source_instance_id": "office-a",
                    "payload_schema": schema({"ticket_number": TEXT}),
                }
            }
        },
    )
    with pytest.raises(PluginError, match="incompatible subscriber contract"):
        install_plugins(current, [source, target])
    assert current.snapshot() == before
