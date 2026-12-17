"""Delayed native actors must not read or mutate the world before their turn."""

from copy import deepcopy
from dataclasses import replace

import pytest

from tests.test_actor_availability import drain
from tests.test_actor_world_event import setup


def delayed_world(delay):
    world, runtime, model, event = setup(send=True)
    registration = runtime.registry.registrations()[0]
    registration.state["scenario"]["triggers"][0]["delivery_delay_sec"] = delay
    event = replace(event, at_sec=0, datetime=world.clock.iso())
    return world, runtime, registration, model, event


@pytest.mark.parametrize("delay", [0, 240, 14400, 86400])
def test_native_actor_business_and_reply_obey_trigger_delay(delay):
    world, runtime, registration, model, event = delayed_world(delay)
    prepared = []
    original = runtime.host.view_provider

    def views(*args):
        prepared.append(world.clock.seconds())
        return original(*args)

    runtime.host.view_provider = views
    runtime._enqueue_event(registration, event)
    if delay:
        drain(runtime)
        assert not model.calls and not prepared
        assert not runtime.has_pending_inference()
        assert world.next_event_sec() == delay
        world.settle_until(delay - 1)
        assert world.get_system("capacity").available("capacity:desk") == 1
        assert not world.get_system("communication").messages
        assert not model.calls
    world.settle_until(delay)
    drain(runtime)
    assert prepared == [delay]
    assert len(model.calls) == 1 and model.result["ok"]
    assert world.get_system("capacity").available("capacity:desk") == 0
    assert world.get_system("communication").messages
    assert runtime.pending_messages() == []  # NPC activity never wakes Main.


def test_delayed_triggers_keep_individual_deadlines_across_restore():
    world, runtime, registration, model, event = delayed_world(20)
    runtime._enqueue_event(registration, event)
    world.settle_until(5)
    second = replace(event, at_sec=5, datetime=world.clock.iso(), event_id="second")
    runtime._enqueue_event(registration, second)
    runtime._enqueue_event(registration, second)
    saved = world.snapshot()
    other, actor, item, model2, _ = delayed_world(20)
    other.restore(saved)
    assert actor.next_wakeup_sec(5) == 20
    other.settle_until(20)
    drain(actor)
    assert len(model2.calls) == 1 and actor.next_wakeup_sec(20) == 25
    other.settle_until(25)
    drain(actor)
    assert len(model2.calls) == 2
    assert not actor._event_queues


def test_shorter_later_trigger_can_run_while_earlier_one_is_delayed():
    world, runtime, registration, model, first = delayed_world(20)
    rule = registration.state["scenario"]["triggers"][0]
    registration.state["scenario"]["triggers"].append(
        {
            **deepcopy(rule),
            "id": "short",
            "event_type": "ShortRequest",
            "delivery_delay_sec": 2,
        }
    )
    runtime._enqueue_event(registration, first)
    world.settle_until(5)
    second = replace(
        first,
        type="ShortRequest",
        at_sec=5,
        datetime=world.clock.iso(),
        event_id="short",
    )
    runtime._enqueue_event(registration, second)
    assert runtime.next_wakeup_sec(5) == 7
    world.settle_until(7)
    drain(runtime)
    assert len(model.calls) == 1
    assert runtime._event_queues[registration.key][0].event_id == first.event_id
    world.settle_until(20)
    drain(runtime)
    assert len(model.calls) == 2


def test_delay_is_combined_with_actor_working_hours():
    world, runtime, registration, model, event = delayed_world(3600)
    registration.actor = replace(
        registration.actor,
        attributes={
            "availability": {
                "timezone": "Asia/Shanghai",
                "hours": {"default": [[9, 18]]},
                "calendar": None,
            }
        },
    )
    runtime._enqueue_event(registration, event)
    assert runtime.next_wakeup_sec(0) == 9 * 3600
    world.settle_until(9 * 3600 - 1)
    assert not model.calls
    world.settle_until(9 * 3600)
    drain(runtime)
    assert len(model.calls) == 1


def test_world_timer_delay_preserves_original_trigger_and_state():
    world, runtime, registration, model, event = delayed_world(0)
    rule = {
        **registration.state["scenario"]["triggers"][0],
        "id": "later",
        "type": "world_time",
        "at_sec": 10,
        "delivery_delay_sec": 5,
        "once": True,
    }
    rule.pop("event_type")
    registration.state["scenario"]["triggers"].append(rule)
    registration.state["proactive_messages"] = [rule]
    registration.wake_at_sec = 10
    world.settle_until(14)
    assert not model.calls and registration.pending_timer_for_sec == 10
    other, restored, item, model2, _ = delayed_world(0)
    item.state["scenario"]["triggers"].append(deepcopy(rule))
    item.state["proactive_messages"] = [deepcopy(rule)]
    item.wake_at_sec = 10
    other.restore(world.snapshot())
    other.settle_until(15)
    drain(restored)
    assert len(model2.calls) == 1
    assert item.state["sent_proactive_ids"] == ["later"]
    assert item.pending_timer_for_sec is None


def test_delay_expiring_after_closing_waits_for_the_next_shift_and_restores():
    world, runtime, registration, model, event = delayed_world(3600)
    registration.actor = replace(
        registration.actor,
        attributes={
            "availability": {
                "timezone": "Asia/Shanghai",
                "hours": {"default": [[9, 18]]},
                "calendar": None,
            }
        },
    )
    arrival = 17 * 3600 + 1800
    world.settle_until(arrival)
    runtime._enqueue_event(
        registration, replace(event, at_sec=arrival, datetime=world.clock.iso())
    )
    world.settle_until(arrival + 3600)
    assert not model.calls and not runtime.has_pending_inference()
    next_shift = 33 * 3600
    assert runtime.next_wakeup_sec(world.clock.seconds()) == next_shift
    saved = world.snapshot()
    world.restore(saved)
    world.settle_until(next_shift)
    drain(runtime)
    assert len(model.calls) == 1


def test_world_timers_run_in_effective_due_order_without_adding_delay_twice():
    world, runtime, registration, model, event = delayed_world(0)
    template = registration.state["scenario"]["triggers"][0]
    timers = [
        {
            **template,
            "id": name,
            "type": "world_time",
            "at_sec": at,
            "delivery_delay_sec": delay,
            "once": True,
        }
        for name, at, delay in [("long", 10, 100), ("short", 20, 2)]
    ]
    for row in timers:
        row.pop("event_type")
    registration.state["scenario"]["triggers"].extend(timers)
    registration.state["proactive_messages"] = timers
    registration.wake_at_sec = 10
    world.settle_until(21)
    assert not model.calls
    world.settle_until(22)
    drain(runtime)
    assert registration.state["sent_proactive_ids"] == ["short"]
    assert runtime.next_wakeup_sec(22) == 110
    world.settle_until(110)
    drain(runtime)
    assert len(model.calls) == 2
    assert registration.state["sent_proactive_ids"] == ["long", "short"]


def test_cut_before_due_keeps_business_unmodified():
    world, runtime, registration, model, event = delayed_world(86400)
    runtime._enqueue_event(registration, event)
    world.settle_until(43200)
    assert not model.calls
    assert world.get_system("capacity").available("capacity:desk") == 1
    assert not world.get_system("communication").messages
    assert runtime.next_wakeup_sec(43200) == 86400
