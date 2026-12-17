"""Detached records for application-owned asynchronous work."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Interrupt:
    """A demand that stalls a pending action until the agent responds.

    Real long-running processes rarely just tick down. Underwriting comes back
    asking for a thyroid ultrasound; the visa centre wants a fresher bank
    statement; the contractor opens a wall and finds a problem that wasn't in
    the drawings. Each pauses that thread of work until a person deals with it.

    ``at_sec`` is when the demand surfaces. From then the action is *blocked*:
    ``track`` reports the demand instead of a result, and waiting longer
    changes nothing. Satisfying it (via the owning app's ``respond``-style tool)
    clears the block and pushes ``resolve_at_sec`` out by ``delay_sec``,
    modelling the time the detour actually costs.
    """

    kind: str  # "document_request", "extra_exam", ...
    at_sec: int  # absolute world second the demand surfaces
    prompt: str  # what the agent is being asked for
    accepts: list[str] = field(default_factory=list)  # accepted response tokens
    delay_sec: int = 86400  # extra delay once satisfied (1 day)
    satisfied: bool = False
    notified: bool = False  # has it been pushed to the inbox yet?

    def is_active(self, now_sec: int) -> bool:
        return (not self.satisfied) and now_sec >= self.at_sec

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "at_sec": self.at_sec,
            "prompt": self.prompt,
            "accepts": list(self.accepts),
            "delay_sec": self.delay_sec,
            "satisfied": self.satisfied,
            "notified": self.notified,
        }


@dataclass
class PendingAction:
    """An async operation awaiting resolution."""

    ref: str  # unique reference (e.g. "APP-0001")
    app_id: str  # which app created it
    description: str  # human-readable ("保险核保中")
    submitted_at_sec: int  # world second it was submitted
    resolve_at_sec: int  # world second it resolves
    resolve_payload: dict[str, Any]  # data to return on resolution
    user_ref: str  # recipient fixed at submission, never the later active user
    revision: int = 0  # incremented only by the queue owner
    notify_on_resolve: bool = True  # push notification when resolved?
    notification_text: str = ""  # notification body
    status: str = "pending"  # pending → resolved / cancelled
    result: dict[str, Any] | None = None
    interrupt: Interrupt | None = None
    # Entities this action rests on (a fabric id, a hotel, a visa slot). If one
    # of them changes under the action's feet — stock runs out, a price moves,
    # a booking is cancelled — the disruption system uses this to find the
    # affected action and interrupt it.
    depends_on: list[str] = field(default_factory=list)

    def active_interrupt(self, now_sec: int) -> Interrupt | None:
        """The demand standing in this action's way at ``now_sec``, if any."""
        itr = self.interrupt
        return itr if (itr and itr.is_active(now_sec)) else None

    def barrier_sec(self) -> int:
        """Earliest world second the clock may advance to for this action.

        An unsatisfied interrupt caps progress at the moment it surfaces: the
        action cannot get past that point until someone deals with it.
        """
        itr = self.interrupt
        if itr and not itr.satisfied:
            return min(self.resolve_at_sec, itr.at_sec)
        return self.resolve_at_sec
