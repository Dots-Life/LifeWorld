"""Durable asynchronous state, business facts, recipients, and owner boundaries."""

from tests.async_action_fixture import settle_action

from tests.kernel_replay import replay_domain_tail

from tests.failstop_assertions import assert_failed_world

from copy import deepcopy
from dataclasses import asdict

import pytest

from lifeworld.core.async_actions import Interrupt, PendingAction
from lifeworld.core.events import CATEGORY_SYSTEM, Event
from lifeworld.core.world import World
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.domain.risk import RiskSystem
from lifeworld.kernel import CommandEnvelope, CommandRejected, WorldFaultedError


def build():
    world = World(seed=73)
    world.ctx.current_user = "resident-a"
    world.register_system(CommunicationSystem(world.ctx))
    world.register_system(RiskSystem(world.ctx))
    return world


def action(**changes):
    values = dict(
        ref="application-a",
        app_id="office",
        description="材料审核",
        user_ref="resident-a",
        submitted_at_sec=0,
        resolve_at_sec=100,
        resolve_payload={"status": "approved", "document": "unconfirmed"},
        notification_text="审核完成，请查看结果。",
    )
    values.update(changes)
    return PendingAction(**values)


def events(world, kind):
    return [row for row in world.kernel.event_store.events() if row["type"] == kind]


@pytest.mark.parametrize("notify", [False, True])
def test_completion_fact_commits_even_when_push_is_disabled_and_targets_original_user(
    notify,
):
    world = build()
    world.async_queue.submit(action(notify_on_resolve=notify))
    world.ctx.current_user = "resident-b"
    world.settle_until(100)
    finished = world.async_queue.get("application-a")
    assert finished.status == "resolved" and finished.revision == 2
    facts = events(world, "AsyncActionResolved")
    assert len(facts) == 1 and facts[0]["payload"]["user"] == "resident-a"
    assert facts[0]["payload"]["notify_on_resolve"] == notify
    notices = world.get_system("communication").notifications
    assert len(notices.get("resident-a", [])) == int(notify)
    assert not notices.get("resident-b")
    count = world.kernel.event_store.position
    world.settle_until(200)
    assert world.kernel.event_store.position == count


def test_submission_and_all_read_surfaces_are_detached_from_owned_state():
    world = build()
    value = action()
    world.async_queue.submit(value)
    value.resolve_payload["status"] = "spoofed"
    world.async_queue.get(value.ref).resolve_payload["status"] = "spoofed"
    world.async_queue.actions.clear()
    snapshot = world.async_queue.snapshot()
    snapshot[0]["resolve_payload"]["status"] = "spoofed"
    assert world.async_queue.get(value.ref).resolve_payload["status"] == "approved"
    assert world.async_queue.get(value.ref).revision == 1


def test_duplicate_reference_cannot_replace_an_existing_action():
    world = build()
    world.async_queue.submit(action())
    before = world.snapshot()
    with pytest.raises(CommandRejected, match="already in use"):
        world.async_queue.submit(action(resolve_payload={"status": "other"}))
    assert world.snapshot() == before


def test_block_response_is_owned_revision_checked_and_reschedules_from_actual_response_time():
    world = build()
    world.async_queue.submit(
        action(interrupt=Interrupt("document", 30, "请补材料", ["doc-a"], 20))
    )
    with pytest.raises(CommandRejected, match="no active request"):
        world.async_queue.respond(
            "application-a", app_id="office", user_ref="resident-a", token="doc-a"
        )
    world.settle_until(200)
    assert world.async_queue.get("application-a").status == "pending"
    assert len(events(world, "AsyncActionBlocked")) == 1
    for app, user, token in [
        ("other", "resident-a", "doc-a"),
        ("office", "resident-b", "doc-a"),
        ("office", "resident-a", "wrong"),
    ]:
        with pytest.raises(CommandRejected):
            world.async_queue.respond(
                "application-a", app_id=app, user_ref=user, token=token
            )
    with pytest.raises(CommandRejected, match="changed before"):
        world.async_queue.respond(
            "application-a",
            app_id="office",
            user_ref="resident-a",
            token="doc-a",
            expected_revision=1,
        )
    result = world.async_queue.respond(
        "application-a",
        app_id="office",
        user_ref="resident-a",
        token="doc-a",
        result_updates={"document": "doc-a"},
    )
    assert result.resolve_at_sec == 220
    world.settle_until(220)
    assert world.async_queue.get("application-a").result["document"] == "doc-a"
    assert len(events(world, "AsyncActionResolved")) == 1
    with pytest.raises(CommandRejected, match="already terminal"):
        world.async_queue.respond(
            "application-a", app_id="office", user_ref="resident-a", token="doc-a"
        )


def test_cancellation_is_owned_terminal_and_cannot_be_resurrected_by_time():
    world = build()
    world.async_queue.submit(action())
    assert not world.async_queue.cancel(
        "application-a", app_id="other", user_ref="resident-a"
    )
    assert not world.async_queue.cancel(
        "application-a", app_id="office", user_ref="resident-b"
    )
    assert world.async_queue.cancel(
        "application-a", app_id="office", user_ref="resident-a"
    )
    assert not world.async_queue.cancel(
        "application-a", app_id="office", user_ref="resident-a"
    )
    world.settle_until(200)
    assert world.async_queue.get("application-a").status == "cancelled"
    assert not events(world, "AsyncActionResolved")


def test_late_submit_failure_invalidates_world():
    world = build()
    world.snapshot()

    def reject(_):
        raise CommandRejected("capacity_unavailable", "no place")

    world.kernel.registry.register_command("test.reject", reject)

    def commit(tx):
        tx.command(
            CommandEnvelope(
                "async.action.submit", asdict(action()), actor_ref="resident-a"
            )
        )
        return tx.command(CommandEnvelope("test.reject", {}))

    result = world.kernel.execute_transaction(commit)
    assert not result.ok and result.error_code == "service_unavailable"
    assert_failed_world(world, "no place")



def test_late_subscriber_fault_retains_unpublished_completion():
    world = build()
    world.async_queue.submit(action())

    def fail(_):
        raise RuntimeError("broken downstream reducer")

    world.bus.subscribe(
        "AsyncActionResolved", fail, subscriber_name="test", priority=9999
    )
    before = deepcopy(world.async_queue.snapshot())
    with pytest.raises(WorldFaultedError):
        world.settle_until(100)
    assert world.async_queue.snapshot() != before
    assert_failed_world(world, "broken downstream reducer")
    assert not events(world, "AsyncActionResolved")



def test_full_lifecycle_replays_from_before_submit_including_notified_and_response_state():
    world = build()
    snapshot, offset = world.snapshot(), world.kernel.event_store.position
    world.async_queue.submit(
        action(interrupt=Interrupt("document", 30, "请补材料", ["doc-a"], 20))
    )
    world.settle_until(30)
    world.async_queue.respond(
        "application-a", app_id="office", user_ref="resident-a", token="doc-a"
    )
    world.settle_until(120)
    replay = build()
    replay_domain_tail(replay, snapshot, world.kernel.event_store.tail(offset))
    assert replay.async_queue.snapshot() == world.async_queue.snapshot()
    assert (
        replay.get_system("communication").snapshot()
        == world.get_system("communication").snapshot()
    )
    count = replay.kernel.event_store.position
    replay.sync()
    assert replay.kernel.event_store.position == count


def test_risk_requests_change_queue_state_through_owner_and_replay_without_duplicate_history():
    world = build()
    world.async_queue.submit(action())
    snapshot, offset = world.snapshot(), world.kernel.event_store.position
    request = Event(
        "AsyncActionDisruptionRequested",
        {
            "ref": "application-a",
            "cause": "OutOfStock",
            "entity_id": "item-a",
            "interrupt": Interrupt(
                "supply_disruption", 0, "请选择替代品", delay_sec=10
            ).to_dict(),
        },
        "system:risk",
        CATEGORY_SYSTEM,
    )
    world.publish_external_event(request)
    world.publish_external_event(request)
    assert world.async_queue.get("application-a").revision == 2
    assert len(world.get_system("risk").disruptions) == 1
    world.sync()
    assert world.async_queue.get("application-a").status == "pending"
    replay = build()
    replay_domain_tail(replay, snapshot, world.kernel.event_store.tail(offset))
    assert replay.async_queue.snapshot() == world.async_queue.snapshot()
    assert replay.get_system("risk").snapshot() == world.get_system("risk").snapshot()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda row: row.pop("user_ref"),
        lambda row: row.pop("revision"),
        lambda row: row.update(revision=0),
        lambda row: row.update(extra="old"),
        lambda row: row.update(status="unknown"),
    ],
)
def test_invalid_current_snapshot_fails_without_partial_restore(mutation):
    world = build()
    world.async_queue.submit(action())
    before = world.async_queue.snapshot()
    malformed = deepcopy(before)
    mutation(malformed[0])
    with pytest.raises(ValueError):
        world.async_queue.restore(malformed)
    assert world.async_queue.snapshot() == before


def test_explicit_fixture_settles_current_detached_action():
    world = build()
    world.async_queue.submit(action())
    assert settle_action(world, "application-a").status == "resolved"


def test_earlier_completion_can_block_another_due_action_at_the_same_moment():
    world = build()
    world.async_queue.submit(action())
    world.async_queue.submit(action(ref="application-b"))

    def block_other(event):
        if event.payload["ref"] == "application-a":
            world.kernel.event_port.publish(
                Event(
                    "AsyncActionDisruptionRequested",
                    {
                        "ref": "application-b",
                        "cause": "supplier_unavailable",
                        "entity_id": "supplier-a",
                        "interrupt": Interrupt(
                            "reschedule", 100, "请重选时段", delay_sec=10
                        ).to_dict(),
                    },
                    "system:risk",
                    CATEGORY_SYSTEM,
                )
            )

    world.bus.subscribe("AsyncActionResolved", block_other, subscriber_name="test-risk")
    world.settle_until(100)
    assert world.async_queue.get("application-a").status == "resolved"
    assert world.async_queue.get("application-b").status == "pending"
    assert world.async_queue.get("application-b").interrupt.notified
    assert (
        len(events(world, "AsyncActionResolved"))
        == len(events(world, "AsyncActionBlocked"))
        == 1
    )


def test_observer_created_immediate_work_settles_before_world_leaves_the_moment(
    monkeypatch,
):
    from lifeworld.plugins.runtime import install_plugin
    from worldengine_sdk import Plugin

    world = build()
    install_plugin(world, Plugin(), package_id="observer-fixture")
    host = world.get_system("plugins")
    original_poll = host.poll
    submitted = []

    def poll(now):
        # Explicit test observer exercises the same owner command API used by
        # App backends; it creates immediate work once, during observer drain.
        if not submitted:
            submitted.append(world.async_queue.submit(action(resolve_at_sec=now)))
        return original_poll(now)

    monkeypatch.setattr(host, "poll", poll)
    world.sync()
    assert world.clock.seconds() == 0
    assert world.async_queue.get("application-a").status == "resolved"


def test_reads_and_due_queries_do_not_create_facts_or_consume_randomness():
    world = build()
    world.async_queue.submit(action())
    snapshot = world.snapshot()
    for _ in range(20):
        assert world.async_queue.next_event_sec(0) == 100
        assert not world.async_queue.has_due(0)
        world.async_queue.pending_for("office")
        world.async_queue.all_pending()
    assert world.snapshot() == snapshot


@pytest.mark.parametrize(
    "change",
    [
        dict(user_ref=" resident-a"),
        dict(resolve_at_sec=-1),
        dict(resolve_at_sec=True),
        dict(interrupt=Interrupt("doc", 0, "补件", satisfied=True)),
    ],
)
def test_invalid_submission_fails_before_creating_any_record_or_fault(change):
    world = build()
    with pytest.raises(CommandRejected):
        world.async_queue.submit(action(**change))
    assert not world.async_queue.actions and not world.kernel.faulted


def test_malformed_response_updates_are_not_coerced_into_empty_object():
    world = build()
    world.async_queue.submit(
        action(interrupt=Interrupt("doc", 0, "请确认", delay_sec=10))
    )
    with pytest.raises(CommandRejected):
        world.async_queue.respond(
            "application-a", app_id="office", user_ref="resident-a", result_updates=[]
        )
    assert not world.async_queue.get("application-a").interrupt.satisfied


def test_risk_disruption_failure_invalidates_world_without_restore():
    world = build()
    world.async_queue.submit(action())
    before = world.async_queue.snapshot()

    def fail(_):
        raise RuntimeError("downstream disruption failure")

    world.bus.subscribe(
        "AsyncActionDisrupted", fail, subscriber_name="test", priority=9999
    )
    with pytest.raises(WorldFaultedError):
        world.publish_external_event(
            Event(
                "AsyncActionDisruptionRequested",
                {
                    "ref": "application-a",
                    "cause": "OutOfStock",
                    "entity_id": "item-a",
                    "interrupt": Interrupt(
                        "supply_disruption", 0, "请重选", delay_sec=10
                    ).to_dict(),
                },
                "system:risk",
                CATEGORY_SYSTEM,
            )
        )
    assert world.async_queue.snapshot() != before
    assert_failed_world(world, "downstream disruption failure")
