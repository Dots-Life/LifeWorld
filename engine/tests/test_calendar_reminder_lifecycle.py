from tests.test_v13_content_mechanisms import domain_world, command


def test_booking_reminder_survives_owner_restore_and_cancellation_suppresses_it():
    world = domain_world()
    world.get_system("reservations").add_resource("room", "office", "Meeting room", capacity=1)
    position = world.kernel.event_store.position
    result = command(world, "reservation.book", {"reservation_id": "meeting", "resource_id": "room", "start_at": world.clock.iso_at(7200), "duration_minutes": 30})
    assert result.ok, result
    schedules = world.kernel.event_store.tail(position)[0]["schedules"]
    assert len(schedules) == 1 and schedules[0]["command"]["kind"] == "calendar.reminder.fire"
    restored = domain_world()
    restored.restore(world.snapshot())
    restored.settle_until(6300)
    reminders = restored.get_system("communication").get_notifications("alice")
    assert len([row for row in reminders if row["kind"] == "CalendarReminderDue"]) == 1
    cancelled = domain_world()
    cancelled.restore(world.snapshot())
    assert command(cancelled, "reservation.cancel", {"reservation_id": "meeting"}).ok
    cancelled.settle_until(6300)
    assert not cancelled.get_system("communication").get_notifications("alice")


def test_title_edits_and_expired_events_do_not_repeat_reminders():
    world = domain_world()
    payload = {"event_id": "meeting", "title": "Meeting", "start_at": world.clock.iso_at(1200), "end_at": world.clock.iso_at(1800), "reminder_minutes": 15}
    assert command(world, "calendar.event.create", payload).ok
    world.settle_until(300)
    assert command(world, "calendar.event.update", {"event_id": "meeting", "title": "New title"}).ok
    world.settle_until(301)
    reminders = world.get_system("communication").get_notifications("alice")
    assert len([row for row in reminders if row["kind"] == "CalendarReminderDue"]) == 1
    world.settle_until(1801)
    assert command(world, "calendar.event.create", {**payload, "event_id": "old"}).ok
    world.settle_until(1802)
    reminders = world.get_system("communication").get_notifications("alice")
    assert len([row for row in reminders if row["kind"] == "CalendarReminderDue"]) == 1
