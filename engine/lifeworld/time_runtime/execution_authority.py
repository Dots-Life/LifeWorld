"""Time eligibility projected from trusted native execution owners.

This controller component never discovers processes, reads traffic,
launches jobs or delivers results. Owners publish atomic, immutable execution
cuts using native task/guest identities. Linux still owns runnable threads,
IPC, timers and wakeups. A runtime must prove a wait's origin; UNKNOWN blocks.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from threading import RLock


class Activity(Enum):
    RUNNABLE = "runnable"
    WAITING = "waiting"
    COMPLETE = "complete"


class Source(Enum):
    VIRTUAL = "virtual"
    CHILD = "child"
    EXTERNAL = "external"
    PASSIVE = "passive"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Wait:
    source: Source
    deadline_ns: int | None = None
    child: str | None = None

    def __post_init__(self):
        if not isinstance(self.source, Source):
            raise ValueError("unrecognized native wait source")
        if self.source is Source.VIRTUAL:
            if type(self.deadline_ns) is not int or self.deadline_ns < 0:
                raise ValueError("virtual wait requires an absolute native deadline")
        elif self.deadline_ns is not None:
            raise ValueError("only a virtual wait owns a deadline")
        if self.source is Source.CHILD:
            if type(self.child) is not str or not self.child:
                raise ValueError("delegation requires a native child identity")
        elif self.child is not None:
            raise ValueError("only delegation references an execution child")


@dataclass(frozen=True)
class Owner:
    identity: str
    activity: Activity
    waits: tuple[Wait, ...] = ()
    children: tuple[Owner, ...] = ()

    def __post_init__(self):
        if type(self.identity) is not str or not self.identity:
            raise ValueError("native owner identity is required")
        if not isinstance(self.activity, Activity):
            raise ValueError("unrecognized native execution state")
        if type(self.waits) is not tuple or type(self.children) is not tuple:
            raise ValueError("execution cuts must be immutable")
        if any(not isinstance(item, Wait) for item in self.waits) or any(
            not isinstance(item, Owner) for item in self.children
        ):
            raise ValueError("invalid native execution cut")
        if (self.activity is Activity.WAITING) != bool(self.waits):
            raise ValueError("only a waiting owner supplies a nonempty wait set")


@dataclass(frozen=True)
class Assessment:
    may_jump: bool
    deadline_ns: int | None
    blocked_by: tuple[str, ...]


def assess(root: Owner, *, now_ns: int) -> Assessment:
    """AND over ownership; every alternative wake source must be accounted for.

    A mixed epoll wait containing a timer and real external work is not a timer
    permission. Internal wait sources refer to existing native children, whose
    eligibility participates in the same reduction. Completed parents retain
    the contribution of children that outlive them.
    """
    if type(now_ns) is not int or now_ns < 0:
        raise ValueError("invalid current virtual cut")
    pending = [root]
    identities = set()
    blockers = []
    deadlines = []
    live = False
    while pending:
        owner = pending.pop()
        if owner.identity in identities:
            raise ValueError("duplicate native identity or cyclic ownership")
        identities.add(owner.identity)
        live |= owner.activity is not Activity.COMPLETE
        pending.extend(owner.children)
        children = {child.identity: child for child in owner.children}
        blocked = owner.activity is Activity.RUNNABLE
        for wait in owner.waits:
            if wait.source is Source.VIRTUAL:
                if wait.deadline_ns < now_ns:
                    raise ValueError("native deadline precedes the committed cut")
                deadlines.append(wait.deadline_ns)
                # Due work must execute before any further positive jump.
                blocked |= wait.deadline_ns == now_ns
            elif wait.source is Source.CHILD:
                child = children.get(wait.child)
                if child is None:
                    raise ValueError("delegation references an unowned child")
                # Native completion must wake/retire the awaiting parent in
                # the same published cut; never jump through the return gap.
                blocked |= child.activity is Activity.COMPLETE
            elif wait.source in {Source.EXTERNAL, Source.UNKNOWN}:
                blocked = True
        if blocked:
            blockers.append(owner.identity)
    if not live:
        blockers.append("execution_complete")
    return Assessment(
        not blockers, min(deadlines) if deadlines else None, tuple(sorted(blockers))
    )


@dataclass(frozen=True)
class Permit:
    revision: int
    at_ns: int


class ExecutionAuthority:
    """Serial admission fence around native snapshots, not a second job manager.

    Runtime ownership transitions use publish() before executing new work. A
    parent-to-child handoff is one cut containing both states. reserve() and
    finish() delimit World settlement; work admitted in that interval is stamped
    at the reserved cut and cannot execute until that settlement completes.
    The caller owns actual parking/wakeup through its native runtime.
    """

    def __init__(self, root: Owner, *, now_ns=0):
        self._assessment = assess(root, now_ns=now_ns)
        self._assessment_at_ns = now_ns
        self._members = self._owner_members(root)
        self._lock = RLock()
        self._root = root
        self._now_ns = now_ns
        self._revision = 0
        self._permit: Permit | None = None
        self._failed = False
        self._needs_owner_cut = False

    @staticmethod
    def _owner_members(root):
        result = {}
        pending = [root]
        while pending:
            owner = pending.pop()
            result[owner.identity] = owner
            pending.extend(owner.children)
        return result

    def _current_assessment(self):
        # Owner cuts are immutable. Only publication or a committed time change
        # can change their reduction; inspect/reserve share that exact result.
        # A publication during settlement is validated at the reserved upper
        # bound, which need not equal the earlier cut returned by the World.
        if self._assessment_at_ns != self._now_ns:
            self._assessment = assess(self._root, now_ns=self._now_ns)
            self._assessment_at_ns = self._now_ns
        return self._assessment

    def publish(self, root: Owner, *, revision: int) -> tuple[int, bool]:
        with self._lock:
            self._healthy()
            if revision != self._revision:
                raise ValueError("stale native ownership publication")
            at = self._permit.at_ns if self._permit is not None else self._now_ns
            assessment = assess(root, now_ns=at)
            if root.identity != self._root.identity:
                raise ValueError("execution root identity changed")

            previous, current = self._members, self._owner_members(root)
            if any(
                previous[key].activity is not Activity.COMPLETE
                for key in previous.keys() - current.keys()
            ):
                raise ValueError(
                    "live execution owner disappeared without native completion"
                )
            self._root = root
            self._members = current
            self._assessment = assessment
            self._assessment_at_ns = at
            self._revision += 1
            if self._permit is None:
                self._needs_owner_cut = False
            # False means native execution must remain parked until finish.
            return at, self._permit is None

    def inspect(self) -> tuple[int, Assessment]:
        with self._lock:
            self._healthy()
            state = self._current_assessment()
            if self._needs_owner_cut:
                state = Assessment(
                    False, state.deadline_ns, ("native_handoff_pending",)
                )
            return self._revision, state

    def reserve(
        self,
        *,
        revision: int,
        next_world_ns: int | None,
        realtime_ceiling_ns: int | None = None,
    ) -> Permit | None:
        with self._lock:
            self._healthy()
            if self._permit is not None:
                raise RuntimeError("a World cut is already reserved")
            if revision != self._revision or self._needs_owner_cut:
                return None
            state = self._current_assessment()
            if "execution_complete" in state.blocked_by:
                return None
            if next_world_ns is not None and (
                type(next_world_ns) is not int or next_world_ns < self._now_ns
            ):
                raise ValueError("invalid World event boundary")
            candidates = [
                value
                for value in (state.deadline_ns, next_world_ns)
                if value is not None
            ]
            if not candidates:
                return None
            target = min(candidates)
            # Runnable/external work forbids a discrete jump, not ordinary
            # elapsed time. The native driver supplies its host-monotonic cap
            # only after all controlled kernel participants have parked.
            if not state.may_jump and target > self._now_ns:
                if realtime_ceiling_ns is None or target > realtime_ceiling_ns:
                    return None
            self._permit = Permit(revision, target)
            return self._permit

    def finish(
        self, permit: Permit, *, committed: bool, actual_ns: int | None = None
    ) -> tuple[int, int]:
        with self._lock:
            self._healthy()
            if permit is not self._permit:
                raise ValueError("unknown or already consumed time permit")
            if not committed:
                self._failed = True
                raise RuntimeError("World cut failed; native execution stays parked")
            actual = permit.at_ns if actual_ns is None else actual_ns
            if type(actual) is not int or not self._now_ns <= actual <= permit.at_ns:
                raise ValueError("World returned a cut outside the reserved bounds")
            self._now_ns = actual
            self._permit = None
            self._needs_owner_cut = True
            self._revision += 1
            # The native owner must now publish any newly ready kernel work.
            # Old timer snapshots at the deadline cannot authorize another jump.
            return self._now_ns, self._revision

    def _healthy(self):
        if self._failed:
            raise RuntimeError("time authority is stopped after failed settlement")
