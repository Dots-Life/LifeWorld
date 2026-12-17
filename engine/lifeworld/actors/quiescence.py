"""Authoritative, read-only proof that the user simulator can no longer speak.

I-17 condition 3. The only path into an evaluated agent session is the
principal Actor's ``message_outbox``. This module answers, from one durable
World cut, whether anything in that World can still cause the principal to
author an outbox message before the world deadline.

The proof is constructive and conservative:

* Every principal-owned source of speech is enumerated explicitly: undelivered
  outbox rows, pending/queued/deferred/in-flight principal turns, scheduled
  phases (``world_time`` / ``proactive_messages``), the user's own registered
  follow-ups (``self_followups``, I-18), a pending principal timer, open
  asynchronous questions, and ``world_event`` triggers.
* A ``world_event`` trigger can only fire when an event of its type reaches the
  principal. NPCs, packages and simulation processes are only ever woken by
  scheduled or queued work. So if the cut contains no pending work at all in
  any World owner (kernel scheduler, projection deliveries, kernel outbox,
  async actions, simulation processes, any Actor's timers/queues/deferrals,
  pending observations in Actor inboxes), no future event can occur and the
  trigger is proven dead. If any such work exists *and* a live world_event
  trigger exists, the result is "possible" (not quiescent) because proving
  that the work cannot produce that event type would require running it.
* Anything this module does not recognise is a blocker, never ignored.

The computation reads only the detached durable state dictionary; it never
syncs, settles, starts inference or mutates the World.
"""

from __future__ import annotations

from typing import Any

SCHEMA_ID = "lifeworld.quiescence"
PRINCIPAL_POLICIES = frozenset({"principal.llm", "principal.rules"})
# Actor state keys that this proof understands for the principal.
_TRIGGER_TYPES = frozenset({"world_time", "world_event", "incoming_message"})


def _blocker(kind: str, **detail: Any) -> dict[str, Any]:
    return {"kind": kind, **detail}


def _due(value: Any, deadline_sec: int | None) -> bool:
    """A due time blocks unless it is provably after the world deadline."""
    if type(value) is not int:
        return True
    return deadline_sec is None or value <= deadline_sec


def _principal_keys(host: dict[str, Any]) -> list[str]:
    return [key for key in host if key.split("|", 1)[0] in PRINCIPAL_POLICIES]


def _pending_world_work(state: dict[str, Any], principal: set[str]) -> list[dict]:
    """Every owner that can still produce a future World event, by identity."""
    work: list[dict] = []
    kernel = state["kernel"]
    for row in kernel["scheduler"]["scheduled"]:
        work.append(
            _blocker(
                "kernel_scheduled_command",
                schedule_id=row.get("schedule_id"),
                due_sec=row.get("due_sec"),
            )
        )
    for row in kernel["projections"]["pending"]:
        work.append(
            _blocker(
                "projection_delivery",
                due_sec=row.get("due_sec"),
                sink=row.get("sink"),
                topic=(row.get("record") or {}).get("topic"),
            )
        )
    for key, rows in kernel["projections"]["inboxes"].items():
        unnoticed = [row for row in rows if not row.get("noticed")]
        if unnoticed:
            work.append(
                _blocker("actor_inbox_unconsumed", consumer=key, count=len(unnoticed))
            )
    for row in kernel["outbox"]["messages"]:
        if row.get("status") == "pending":
            work.append(
                _blocker(
                    "kernel_outbox_pending",
                    effect_id=row.get("effect_id"),
                    not_before_sec=row.get("not_before_sec"),
                )
            )
    for row in state["async_queue"]:
        if row.get("status") == "pending":
            work.append(_blocker("async_action_pending", ref=row.get("ref")))
    simulation = state["systems"].get("simulation")
    if simulation is not None:
        for process_id, row in (simulation.get("runtime") or {}).items():
            if row.get("enabled") and row.get("next_due_sec") is not None:
                work.append(
                    _blocker(
                        "simulation_process_due",
                        process_id=process_id,
                        due_sec=row.get("next_due_sec"),
                    )
                )
    actors = state["actors"]
    for key, row in actors["host"].items():
        if key in principal:
            continue
        if row.get("wake_at_sec") is not None or (
            row.get("pending_timer_for_sec") is not None
        ):
            work.append(
                _blocker(
                    "actor_timer",
                    actor=key,
                    wake_at_sec=row.get("wake_at_sec"),
                    pending_timer_for_sec=row.get("pending_timer_for_sec"),
                )
            )
    for key, queue in actors["event_queues"].items():
        if key not in principal and queue:
            work.append(_blocker("actor_turn_queued", actor=key, count=len(queue)))
    for key, entry in actors["deferred"].items():
        if key not in principal:
            work.append(
                _blocker(
                    "actor_turn_deferred",
                    actor=key,
                    resume_at_sec=entry.get("resume_at_sec"),
                    blocked_on=entry.get("blocked_on") is not None,
                )
            )
    for key, rows in actors["corrections"].items():
        if key not in principal and rows:
            work.append(_blocker("actor_correction_pending", actor=key))
    return work


def assess(
    state: dict[str, Any],
    *,
    deadline_sec: int | None,
    inflight_actor_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Return ``{quiescent, blockers, evidence}`` for one durable World cut.

    ``state`` is a durable cut (``WorldStateStore.snapshot()``-shaped, without
    the commit journal). ``inflight_actor_keys`` are live inference identities
    that the durable cut cannot represent; any one of them blocks.
    """
    blockers: list[dict[str, Any]] = []
    actors = state.get("actors")
    if actors is None:
        return {
            "quiescent": False,
            "blockers": [_blocker("actor_runtime_absent")],
            "evidence": {},
        }
    now = state["world_sec"]
    host = actors["host"]
    principal = set(_principal_keys(host))
    if not principal:
        blockers.append(_blocker("principal_absent"))
    for key in inflight_actor_keys:
        blockers.append(_blocker("actor_inference_inflight", actor=key))

    # (c) Undelivered outbox rows: pending until native acceptance, including
    # delayed replies. A pending row past the deadline cannot be delivered.
    for row in actors["message_outbox"]:
        if row.get("status") == "pending" and _due(
            row.get("deliver_after_sec"), deadline_sec
        ):
            blockers.append(
                _blocker(
                    "outbox_undelivered",
                    message_id=row.get("message_id"),
                    deliver_after_sec=row.get("deliver_after_sec"),
                )
            )
    # Asynchronous questions still awaiting the principal can author a reply.
    for question_id, row in (actors.get("questions") or {}).items():
        if row.get("state") == "PENDING":
            blockers.append(_blocker("question_pending", question_id=question_id))

    live_event_triggers: list[dict[str, Any]] = []
    for key in sorted(principal):
        row = host[key]
        item = row.get("state") or {}
        if key in actors["event_queues"] and actors["event_queues"][key]:
            blockers.append(
                _blocker(
                    "principal_turn_queued",
                    actor=key,
                    count=len(actors["event_queues"][key]),
                )
            )
        if key in actors["deferred"]:
            blockers.append(_blocker("principal_turn_deferred", actor=key))
        if actors["corrections"].get(key):
            blockers.append(_blocker("principal_correction_pending", actor=key))
        if row.get("pending_timer_for_sec") is not None:
            blockers.append(
                _blocker(
                    "principal_timer_pending",
                    actor=key,
                    scheduled_for_sec=row["pending_timer_for_sec"],
                )
            )
        retry = row.get("timer_retry_not_before_sec")
        if retry is not None and _due(retry, deadline_sec):
            blockers.append(
                _blocker("principal_timer_retry", actor=key, not_before_sec=retry)
            )
        # (a) Undelivered scheduled phases. ``sent_proactive_ids`` is the
        # durable firing receipt; a phase becomes effective at at_sec + delay.
        sent = set(item.get("sent_proactive_ids") or ())
        for phase in item.get("proactive_messages") or ():
            if phase.get("id") in sent:
                continue
            effective = phase.get("at_sec")
            if type(effective) is int and type(phase.get("delivery_delay_sec")) is int:
                effective += phase["delivery_delay_sec"]
            else:
                effective = None
            if _due(effective, deadline_sec):
                blockers.append(
                    _blocker(
                        "scheduled_phase_pending",
                        actor=key,
                        trigger_id=phase.get("id"),
                        effective_at_sec=effective,
                    )
                )
        # Rule principals hold delayed replies in their own state.
        for pending in item.get("rule_pending_replies") or ():
            if _due(pending.get("at_sec"), deadline_sec):
                blockers.append(
                    _blocker(
                        "principal_reply_delayed",
                        actor=key,
                        at_sec=pending.get("at_sec"),
                    )
                )
        # (d) I-18: the user's own registered follow-ups. Registration is the
        # proof the user may still speak; no reply text is ever parsed. An
        # entry due after the deadline cannot fire before settlement.
        followups = item.get("self_followups") or ()
        if not isinstance(followups, (list, tuple)):
            blockers.append(_blocker("principal_followups_unreadable", actor=key))
            followups = ()
        for followup in followups:
            if _due(followup.get("at_sec"), deadline_sec):
                blockers.append(
                    _blocker(
                        "self_followup_pending",
                        actor=key,
                        followup_id=followup.get("followup_id"),
                        due_at_sec=followup.get("at_sec"),
                        intends_to_notify=followup.get("intends_to_notify"),
                    )
                )
        wake = row.get("wake_at_sec")
        explained = (
            {
                phase.get("at_sec")
                for phase in item.get("proactive_messages") or ()
                if phase.get("id") not in sent
            }
            | {pending.get("at_sec") for pending in item.get("rule_pending_replies") or ()}
            | {followup.get("at_sec") for followup in followups}
        )
        if wake is not None and wake not in explained and _due(wake, deadline_sec):
            # A wake not explained by an unsent phase or a delayed reply (whose
            # effective time was judged above) is an unknown wake: it blocks.
            blockers.append(_blocker("principal_wake", actor=key, wake_at_sec=wake))
        scenario = item.get("scenario")
        if not isinstance(scenario, dict) or not isinstance(
            scenario.get("triggers"), list
        ):
            blockers.append(_blocker("principal_scenario_unreadable", actor=key))
            continue
        fired = set(item.get("fired_scenario_trigger_ids") or ())
        for trigger in scenario["triggers"]:
            kind = trigger.get("type")
            if kind not in _TRIGGER_TYPES:
                blockers.append(
                    _blocker("principal_trigger_unknown", actor=key, type=kind)
                )
            elif (
                kind == "world_event"
                # Product messages addressed to the user (e.g. an NPC reply)
                # are World events too. UserMessageDelivered only originates
                # from the agent's own delivery, owned by conditions 1 and 2.
                or kind == "incoming_message"
                and trigger.get("event_type") != "UserMessageDelivered"
            ) and not (trigger.get("once") is True and trigger.get("id") in fired):
                live_event_triggers.append(
                    {
                        "actor": key,
                        "trigger_id": trigger.get("id"),
                        "event_type": trigger.get("event_type"),
                    }
                )

    # (b) world_event triggers: proven dead only when no World owner holds any
    # pending work that could ever produce another event.
    pending_work = _pending_world_work(state, principal)
    if live_event_triggers and (pending_work or inflight_actor_keys):
        for trigger in live_event_triggers:
            blockers.append(
                _blocker(
                    "world_event_possible",
                    **trigger,
                    pending_work=pending_work[:16],
                    pending_work_count=len(pending_work),
                )
            )
    return {
        "quiescent": not blockers,
        "blockers": blockers,
        "evidence": {
            "world_sec": now,
            "deadline_sec": deadline_sec,
            "principals": sorted(principal),
            "live_world_event_triggers": live_event_triggers,
            "pending_world_work_count": len(pending_work),
            "outbox_rows": len(actors["message_outbox"]),
        },
    }


def quiescence_response(durable_state, *, deadline_sec, inflight_actor_keys=()):
    """Read one durable cut and return the endpoint payload.

    ``durable_state`` is a ``WorldStateStore``. Its in-memory reference is
    replaced only after a journal append is fsynced, so one captured reference
    is one recoverable cut (same contract as ``pending_user_messages``).
    """
    state = durable_state._state
    cut_id = {
        "journal_sequence": durable_state.journal.head_sequence,
        "event_offset": state["kernel"]["event_offset"],
        "actor_revision": (state["actors"] or {}).get("persistence_revision"),
        "world_sec": state["world_sec"],
    }
    try:
        result = assess(
            state,
            deadline_sec=deadline_sec,
            inflight_actor_keys=tuple(inflight_actor_keys),
        )
    except (KeyError, TypeError, AttributeError) as error:
        # Unreadable state is undecidable: never quiescent.
        result = {
            "quiescent": False,
            "blockers": [
                _blocker("state_unreadable", error=f"{type(error).__name__}: {error}")
            ],
            "evidence": {},
        }
    return {
        "schema_id": SCHEMA_ID,
        "cut": cut_id,
        "world_time": state["datetime"],
        **result,
    }
