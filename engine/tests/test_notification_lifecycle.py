"""Messages becoming available do not imply the resident has read them."""

from tests.kernel_replay import replay_domain_tail

from copy import deepcopy

from lifeworld.core.world import World
from lifeworld.domain.communication import CommunicationSystem
from lifeworld.kernel import CommandRejected
from lifeworld.server.notification_files import export_notifications
from tests.test_personal_development import call, query, envelope


def build():
    world = World(seed=41)
    world.register_system(CommunicationSystem(world.ctx))
    return world


def publish(world, **changes):
    return call(
        world,
        "communication.notification.publish",
        actor="office",
        **{
            **dict(
                notification_id="n1",
                recipient_ref="resident",
                title="结果通知",
                body="您的申请已有结果，请查看材料。",
                kind="result",
                reference_ref="case:1",
                delivery_delay_sec=10,
                expires_at_sec=100,
            ),
            **changes,
        },
    )


def test_publish_deliver_read_expire_have_distinct_times_and_queries_never_acknowledge(
    tmp_path,
):
    world = build()
    assert publish(world).ok
    assert query(world, "communication.notifications.read")["notifications"] == []
    assert (
        query(world, "communication.notification.read", notification_id="n1")[
            "notification"
        ]
        is None
    )
    assert not call(
        world, "communication.notification.mark_read", notification_id="n1"
    ).ok
    world.settle_until(10)
    before = deepcopy(world.snapshot())
    notes = query(world, "communication.notifications.read")["notifications"]
    assert notes[0]["status"] == "delivered" and not notes[0]["read"]
    assert not call(
        world,
        "communication.notification.mark_read",
        actor="intruder",
        notification_id="n1",
    ).ok
    assert world.snapshot() == before
    export_notifications(world.get_system("communication"), tmp_path, "resident")
    assert len(list(tmp_path.glob("*.txt"))) == 1
    assert call(world, "communication.notification.mark_read", notification_id="n1").ok
    world.settle_until(20)
    assert call(world, "communication.notification.mark_read", notification_id="n1").ok
    row = query(world, "communication.notification.read", notification_id="n1")[
        "notification"
    ]
    assert row["published_at"] == world.clock.iso_at(0) and row["delivered_at"] == row[
        "read_at"
    ] == world.clock.iso_at(10)
    assert (
        query(world, "communication.notifications.read", unread_only=True)[
            "notifications"
        ]
        == []
    )
    world.settle_until(100)
    assert query(world, "communication.notifications.read")["notifications"] == []
    export_notifications(world.get_system("communication"), tmp_path, "resident")
    assert list(tmp_path.glob("*.txt")) == []


def test_expiry_before_delivery_and_early_internal_command_never_expose_body():
    world = build()
    assert publish(world, expires_at_sec=5).ok
    assert call(world, "communication.notification.deliver", notification_id="n1").ok
    assert query(world, "communication.notifications.read")["notifications"] == []
    world.settle_until(10)
    row = world.get_system("communication").notification("n1")
    assert row["status"] == "expired" and row["delivered_at_sec"] is None
    assert (
        query(world, "communication.notification.read", notification_id="n1")[
            "notification"
        ]
        is None
    )
    assert world.kernel.scheduler.next_due_sec() is None


def test_failed_transaction_leaves_no_published_notice_and_tail_preserves_future_delivery(
    tmp_path,
):
    world = build()
    before = deepcopy(world.snapshot())

    def transaction(tx):
        tx.command(
            envelope(
                "communication.notification.publish",
                actor="office",
                notification_id="n1",
                recipient_ref="resident",
                title="Result",
                body="Body",
                kind="result",
                reference_ref="",
                delivery_delay_sec=10,
                expires_at_sec=100,
            )
        )
        raise CommandRejected("late_rejection", "no business admission")

    rejection = world.kernel.execute_transaction(transaction)
    assert not rejection.ok and rejection.error_code == "late_rejection"
    assert world.kernel.status == "RUNNING"
    assert world.snapshot() == before
    export_notifications(world.get_system("communication"), tmp_path, "resident")
    assert list(tmp_path.iterdir()) == []
    position = world.kernel.event_store.position
    assert publish(world).ok
    other = build()
    replay_domain_tail(other, before, world.kernel.event_store.tail(position))
    for current in (world, other):
        current.settle_until(10)
        assert call(
            current, "communication.notification.mark_read", notification_id="n1"
        ).ok
    assert (
        other.get_system("communication").snapshot()
        == world.get_system("communication").snapshot()
    )



def test_file_projection_does_not_follow_predictable_temporary_symlink(tmp_path):
    import hashlib

    world = build()
    assert publish(world).ok
    world.settle_until(10)
    protected = tmp_path / "private.txt"
    protected.write_text("original", encoding="utf-8")
    name = "notice-" + hashlib.sha256(b"n1").hexdigest() + ".txt"
    (tmp_path / (name + ".tmp")).symlink_to(protected)
    export_notifications(world.get_system("communication"), tmp_path, "resident")
    assert protected.read_text(encoding="utf-8") == "original"
    assert (tmp_path / name).is_file() and not (tmp_path / name).is_symlink()
