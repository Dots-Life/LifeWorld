"""The user's own follow-ups (I-18 A): "I'll come back to this in N seconds".

A follow-up is a private, durable entry in the principal Actor's state, a
sibling of ``proactive_messages``. It never reaches the agent. When due it wakes
the simulator through the existing ``ActorPolicyTimer`` path; the policy turns
it into an ordinary turn whose context carries the private note. The only cap
is the world deadline: an entry due after it is refused at registration.

State fields (all optional for snapshots written before I-18):

``self_followups``          pending entries, see ``schedule``
``fired_self_followups``    entries whose wake turn completed, with fired time
``cancelled_self_followups`` entries the user cancelled, with cancel time
``followup_sequence``       monotonically increasing identity counter
"""

from __future__ import annotations

from copy import deepcopy

SCHEDULE_TOOL = "schedule_own_followup"
CANCEL_TOOL = "cancel_own_followup"
MAX_NOTE_CHARS = 2000


def pending(state) -> list[dict]:
    return sorted(
        state.get("self_followups") or (),
        key=lambda row: (row["at_sec"], row["followup_id"]),
    )


def tools() -> dict:
    return {
        SCHEDULE_TOOL: {
            "kind": "followup",
            "description": (
                "给自己定一个之后再处理的时间（私人备忘，助理看不到）。"
                "需要时间办事时使用：去银行或营业厅、午休、开会、陪家人、等别人回音等，"
                "时长按常识自己估计。到时间你会再被叫起来，结合这段时间发生的事情决定"
                "是告诉助理、继续等，还是再定一次。可以和立即回复同时使用，也可以在"
                "保持静默时单独使用。答应了助理“办好告诉你”就要定好这个时间。"
                "时间不能晚于这件事的截止时间。"
            ),
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "after_sec": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "从现在起多少秒后再处理",
                    },
                    "note": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_NOTE_CHARS,
                        "description": "写给自己的备忘：打算做什么、到时要看什么",
                    },
                    "intends_to_notify": {
                        "type": "boolean",
                        "description": "到时是否打算主动告诉助理结果",
                    },
                },
                "required": ["after_sec", "note"],
            },
        },
        CANCEL_TOOL: {
            "kind": "followup",
            "description": (
                "取消自己之前定的某个跟进时间（例如事情已经提前办完或改主意了）。"
                "要改时间就先取消，再重新定一个。"
            ),
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"followup_id": {"type": "string", "minLength": 1}},
                "required": ["followup_id"],
            },
        },
    }


def apply_tool(runtime, registration, name, arguments, *, event, turn_id=""):
    """Return ``(next_state, tool_value)``; ``ValueError`` is a tool refusal."""
    state = deepcopy(registration.state)
    now = runtime.ctx.clock.seconds()
    rows = list(state.get("self_followups") or ())
    if name == CANCEL_TOOL:
        identity = arguments["followup_id"]
        row = next((r for r in rows if r["followup_id"] == identity), None)
        if row is None:
            raise ValueError("没有这个未到期的跟进，可能已经到期或已取消")
        state["self_followups"] = [r for r in rows if r["followup_id"] != identity]
        state["cancelled_self_followups"] = [
            *(state.get("cancelled_self_followups") or ()),
            {**row, "cancelled_at_sec": now, "cancelled_event_id": event.event_id},
        ]
        return state, {"cancelled": identity}
    if name != SCHEDULE_TOOL:
        raise ValueError("unknown follow-up tool")
    after = arguments["after_sec"]
    if type(after) is not int or after < 1:
        raise ValueError("after_sec must be a positive integer")
    note = arguments["note"].strip()
    if not note:
        raise ValueError("note must not be empty")
    at_sec = now + after
    deadline = getattr(runtime, "world_deadline_sec", None)
    if deadline is not None and at_sec > deadline:
        raise ValueError(
            "这个时间晚于这件事的截止时间（"
            + runtime.ctx.clock.iso_at(deadline)
            + "），不能这样安排；请在截止前处理，或者现在就跟助理说明。"
        )
    sequence = int(state.get("followup_sequence") or 0) + 1
    row = {
        "followup_id": f"followup-{sequence}",
        "at_sec": at_sec,
        "note": note,
        "intends_to_notify": bool(arguments.get("intends_to_notify", False)),
        "registered_at_sec": now,
        "registered_event_id": event.event_id,
        "registered_turn_id": turn_id,
    }
    state["followup_sequence"] = sequence
    state["self_followups"] = [*rows, row]
    return state, {
        "followup_id": row["followup_id"],
        "due_at": runtime.ctx.clock.iso_at(at_sec),
    }


def mark_fired(state, identities, *, at_sec, event_id):
    """Retire the follow-ups a completed wake turn handled."""
    identities = set(identities)
    if not identities:
        return state
    rows = list(state.get("self_followups") or ())
    fired = [r for r in rows if r["followup_id"] in identities]
    state["self_followups"] = [r for r in rows if r["followup_id"] not in identities]
    state["fired_self_followups"] = [
        *(state.get("fired_self_followups") or ()),
        *({**r, "fired_at_sec": at_sec, "fired_event_id": event_id} for r in fired),
    ]
    return state
