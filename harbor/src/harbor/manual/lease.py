"""A single operator's hold on a single trial, and its fencing token.

Two failures make a session lease necessary rather than decorative.

The first is the returning browser. An operator's laptop sleeps, their lease
expires, the trial is reclaimed and handed to someone else -- and then the old
tab wakes up and posts the click it was holding. Without a fence that click
lands on a trial the operator no longer owns, corrupting a stranger's
trajectory. So every mutating request carries the fence it believes is current,
and the holder rejects anything below its own. This is the standard remedy for
the same problem distributed storage has with a stalled writer.

The second is time itself. ``expires_at`` alone cannot answer "is this lease
live", because a process that stopped writing heartbeats is a process that
cannot be trusted to have stopped acting. The lease therefore expires by clock
*and* is renewed only by an explicit heartbeat, so a wedged worker loses its
hold rather than silently keeping it.

This module owns no I/O and no policy about who may claim what. It is the
in-process invariant that a gateway and a control plane both check against.
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

DEFAULT_LEASE_TTL_SEC = 900.0
_MIN_LEASE_TTL_SEC = 30.0
_MAX_LEASE_TTL_SEC = 6 * 60 * 60.0


class LeaseError(RuntimeError):
    """A fail-closed violation of the session lease contract."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value


@dataclass(frozen=True)
class SessionLease:
    """One operator's fenced, expiring hold on one trial."""

    trial_name: str
    operator_id: str
    #: Monotonic per-trial counter. Every new hold increments it, so a token
    #: from a previous hold is arithmetically distinguishable from the current
    #: one -- not merely different.
    fence: int
    #: Bearer secret proving the request comes from the holder rather than from
    #: someone who guessed the fence number.
    token: str
    granted_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        if not self.trial_name.strip():
            raise ValueError("session lease requires a trial name")
        if not self.operator_id.strip():
            raise ValueError("session lease requires an operator id")
        if self.fence < 1:
            raise ValueError("session lease fence must start at 1")
        if not self.token:
            raise ValueError("session lease requires a token")
        _aware(self.granted_at, "granted_at")
        _aware(self.expires_at, "expires_at")
        if self.expires_at <= self.granted_at:
            raise ValueError("session lease must expire after it is granted")

    def is_expired(self, now: datetime) -> bool:
        return _aware(now, "now") >= self.expires_at

    def remaining_sec(self, now: datetime) -> float:
        return max(0.0, (self.expires_at - _aware(now, "now")).total_seconds())


class SessionLeaseHolder:
    """The authority on which lease, if any, currently owns one trial.

    Deliberately not thread-safe on its own: it is driven from one asyncio loop
    inside the worker that owns the trial. Putting the invariant here rather
    than in the gateway means a bug in a transport cannot mint authority.
    """

    def __init__(
        self,
        trial_name: str,
        *,
        ttl_sec: float = DEFAULT_LEASE_TTL_SEC,
    ):
        if not trial_name.strip():
            raise ValueError("lease holder requires a trial name")
        if not _MIN_LEASE_TTL_SEC <= ttl_sec <= _MAX_LEASE_TTL_SEC:
            raise ValueError(
                "session lease ttl must be between "
                f"{_MIN_LEASE_TTL_SEC:g} and {_MAX_LEASE_TTL_SEC:g} seconds"
            )
        self._trial_name = trial_name
        self._ttl = timedelta(seconds=ttl_sec)
        self._lease: SessionLease | None = None
        # Never reset, and never reused even after release: a fence that could
        # repeat would let an old token become valid again.
        self._issued = 0

    @property
    def current(self) -> SessionLease | None:
        return self._lease

    @property
    def fence(self) -> int:
        return self._issued

    def grant(
        self,
        operator_id: str,
        *,
        now: datetime | None = None,
    ) -> SessionLease:
        """Give this trial to an operator, refusing to take it from a live one."""
        moment = _aware(now or datetime.now(UTC), "now")
        held = self._lease
        if held is not None and not held.is_expired(moment):
            if held.operator_id == operator_id:
                # A re-claim by the same operator is a reconnect, not a second
                # claim: idempotent by contract, so a retried request cannot
                # produce two holds on one trial.
                return held
            raise LeaseError(
                "lease_held",
                f"trial {self._trial_name} is already held by another operator",
            )
        self._issued += 1
        self._lease = SessionLease(
            trial_name=self._trial_name,
            operator_id=operator_id,
            fence=self._issued,
            token=secrets.token_urlsafe(32),
            granted_at=moment,
            expires_at=moment + self._ttl,
        )
        return self._lease

    def authorize(
        self,
        *,
        fence: int,
        token: str,
        now: datetime | None = None,
    ) -> SessionLease:
        """Admit one mutating request, or refuse with a specific reason."""
        moment = _aware(now or datetime.now(UTC), "now")
        held = self._lease
        if held is None:
            raise LeaseError(
                "lease_absent", f"trial {self._trial_name} has no active lease"
            )
        if held.is_expired(moment):
            raise LeaseError(
                "lease_expired",
                f"the lease on trial {self._trial_name} expired at "
                f"{held.expires_at.isoformat()}",
            )
        if type(fence) is not int or fence != held.fence:
            # Covers the woken-up tab: its fence is lower than the current one.
            raise LeaseError(
                "lease_fenced",
                f"request presented lease fence {fence!r}, but the current "
                f"fence is {held.fence}",
            )
        if type(token) is not str or not hmac.compare_digest(token, held.token):
            raise LeaseError("lease_token_invalid", "session lease token is invalid")
        return held

    def heartbeat(
        self,
        *,
        fence: int,
        token: str,
        now: datetime | None = None,
    ) -> SessionLease:
        """Extend an authorized lease. Renewal is never implicit in other work."""
        moment = _aware(now or datetime.now(UTC), "now")
        held = self.authorize(fence=fence, token=token, now=moment)
        self._lease = replace(held, expires_at=moment + self._ttl)
        return self._lease

    def release(self, *, reason: str) -> SessionLease | None:
        """Drop the current hold. The fence is not rewound."""
        if not reason.strip():
            raise ValueError("releasing a lease requires a reason")
        released, self._lease = self._lease, None
        return released

    def expire_if_due(self, *, now: datetime | None = None) -> SessionLease | None:
        """Release a lease whose time has run out; return it if that happened."""
        moment = _aware(now or datetime.now(UTC), "now")
        held = self._lease
        if held is None or not held.is_expired(moment):
            return None
        self._lease = None
        return held
