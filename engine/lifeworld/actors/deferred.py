"""Durable actor work parked outside the active inference queue."""

from copy import deepcopy

from .availability import next_available
from .protocol import ActorEventView


def defer(runtime, registration, events, *, blocked_on=None):
    key = registration.key
    now = runtime.ctx.clock.seconds()
    entry = runtime._deferred.get(key)
    if entry is None:
        entry = runtime._deferred[key] = dict(
            events=[],
            suspended_at_sec=now,
            resume_at_sec=next_available(registration.actor, runtime.ctx.clock, now),
            blocked_on=None,
        )
    if blocked_on is not None:
        entry["blocked_on"] = dict(
            instance_id=blocked_on.instance_id, incident_id=blocked_on.incident_id
        )
    identifiers = {e.event_id for e in entry["events"] if e.event_id}
    for event in events:
        if event.event_id and event.event_id in identifiers:
            continue
        entry["events"].append(event)
        identifiers.add(event.event_id)
    runtime._touch()


def resume(runtime, now):
    for key, entry in list(runtime._deferred.items()):
        blocked = entry["blocked_on"]
        if blocked is not None:
            service = runtime.ctx.get_system("plugins").instances[
                blocked["instance_id"]
            ]
            if service.failure is not None:
                continue
        due = entry["resume_at_sec"]
        if due is None or due > now:
            continue
        registration = runtime.registry.get(*key)
        due = next_available(registration.actor, runtime.ctx.clock, now)
        if due is None or due > now:
            entry.update(suspended_at_sec=now, resume_at_sec=due, blocked_on=None)
            runtime._touch()
            continue
        runtime._deferred.pop(key)
        runtime._event_queues.setdefault(key, []).extend(entry["events"])
        runtime._touch()


def snapshot(runtime):
    return {
        "|".join(key): {
            **deepcopy(entry),
            "events": [runtime._event_state(event) for event in entry["events"]],
        }
        for key, entry in runtime._deferred.items()
    }


def validate(runtime, value, host, queues):
    if type(value) is not dict or set(value) - set(host):
        raise ValueError("Actor deferred queues contain unregistered actors")
    result = {}
    event_fields = {
        "type",
        "payload",
        "at_sec",
        "datetime",
        "event_id",
        "causal_chain_id",
    }
    for identity, entry in value.items():
        if type(entry) is not dict or set(entry) != {
            "events",
            "suspended_at_sec",
            "resume_at_sec",
            "blocked_on",
        }:
            raise ValueError("Invalid Actor deferred queue")
        key = tuple(identity.split("|"))
        if key in queues or type(entry["events"]) is not list or not entry["events"]:
            raise ValueError("Actor work must occupy exactly one nonempty queue")
        start, due = entry["suspended_at_sec"], entry["resume_at_sec"]
        if type(start) is not int or not 0 <= start <= runtime.ctx.clock.seconds():
            raise ValueError("Invalid Actor suspension time")
        actor = runtime.registry.get(*key).actor
        expected = next_available(actor, runtime.ctx.clock, start)
        if due != expected or (due is not None and type(due) is not int):
            raise ValueError(
                "Actor resume time disagrees with the declared availability"
            )
        blocked = entry["blocked_on"]
        if blocked is not None and (
            type(blocked) is not dict
            or set(blocked) != {"instance_id", "incident_id"}
            or any(type(v) is not str or not v for v in blocked.values())
            or not runtime.ctx.has_system("plugins")
            or blocked["instance_id"] not in runtime.ctx.get_system("plugins").instances
        ):
            raise ValueError("Invalid Actor blocked service")
        events = []
        for row in entry["events"]:
            if type(row) is not dict or set(row) != event_fields:
                raise ValueError("Invalid Actor deferred event")
            event = ActorEventView(**row)
            if event.at_sec > runtime.ctx.clock.seconds():
                raise ValueError("Actor deferred event is in the future")
            if (
                event.type == "ActorPolicyTimer"
                and event.payload.get("scheduled_for")
                != host[identity]["pending_timer_for_sec"]
            ):
                raise ValueError("Actor deferred timer differs from its pending timer")
            events.append(event)
        identifiers = [e.event_id for e in events if e.event_id]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("Duplicate Actor deferred event identity")
        result[key] = {**deepcopy(entry), "events": events}
    return result
