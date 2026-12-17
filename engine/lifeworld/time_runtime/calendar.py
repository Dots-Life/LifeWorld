"""Linux external-time driver with native parking and host operation admission.

REQUEST registers a deadline. WAIT is the kernel/driver's actual parked state.
RUN requires an authorized native cut bounded by the next World event. World
state is materialized at its own events and before consumers enter operation().
Host work enters through operation()
*before* its owning runtime publishes or starts it; queued work really awaits
admission, rather than merely being described as parked in a snapshot.
"""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import dataclass, field
from enum import IntEnum
import struct
import time
import logging
from typing import Awaitable, Callable

from .execution_authority import Activity, ExecutionAuthority, Owner, Source, Wait

MESSAGE = struct.Struct("=IIQ")
NO_EVENT = (1 << 63) - 1  # Linux idle and the device scheduler's passive sentinel.


class CalendarClosedError(RuntimeError):
    """An explicitly stopped clock cannot admit another native operation."""


class Op(IntEnum):
    ACK = 0
    START = 1
    REQUEST = 2
    WAIT = 3
    GET = 4
    UPDATE = 5
    RUN = 6
    FREE_UNTIL = 7
    GET_TOD = 8
    BROADCAST = 9
    # Private UML control extension; never a guest application clock API.
    WORLD_DEADLINE = 0x4C570001
    DEADLINE_CAPABILITY = 0x4C570002


@dataclass(eq=False)
class Participant:
    writer: asyncio.StreamWriter
    identity: int | None = None
    requested_ns: int | None = None
    waiting: bool = False
    wait_flags: int = 0
    connected: bool = True
    outstanding: dict[int, str] = field(default_factory=dict)
    reported_ns: int = 0
    run_ns: int = 0


class Operation:
    """A permit for an existing native operation, not a job or result service."""

    def __init__(self, clock: Calendar, identity: str, admission: asyncio.Event):
        self.clock, self.identity = clock, identity
        self._admission = admission
        self.admitted_at_ns = None if clock._settling else clock.now_ns
        self._finished = False

    async def __aenter__(self):
        try:
            await self._admission.wait()
            await self.clock._released.wait()
            self.clock._healthy()
        except BaseException:
            # Cancellation or terminal admission rejection precedes the body.
            # Retire that exact lifetime atomically, including during a cut.
            self._finished = True
            self.clock._retire(self.identity)
            raise
        self.admitted_at_ns = self.clock.now_ns
        return self

    async def __aexit__(self, *_):
        await self.clock._released.wait()
        if self._finished:
            raise RuntimeError("native operation already returned")
        try:
            # Close stops grants before request owners are cancelled. Their
            # final exit only retires ownership; it must not require a live
            # clock or turn deliberate teardown into a new runtime failure.
            if not self.clock._closed:
                self.clock._healthy()
        finally:
            self._finished = True
            self.clock._retire(self.identity)


class Calendar:
    def __init__(
        self,
        epoch_ns: int,
        settle: Callable[[int, int], Awaitable[int]],
        next_event: Callable[[], Awaitable[int | None]],
        *,
        participant_roles: dict[int, str],
        host_monotonic_ns: Callable[[], int] = time.monotonic_ns,
        world_resolution_ns: int = 1,
        profile_time: bool = True,
        world_deadline_ns: int | None = None,
    ):
        if not participant_roles or any(
            type(key) is not int or key < 0 or role not in {"kernel", "device"}
            for key, role in participant_roles.items()
        ):
            raise ValueError("native time participants require explicit trusted roles")
        self.epoch_ns, self.settle, self.next_event = epoch_ns, settle, next_event
        if world_deadline_ns is not None and (
            type(world_deadline_ns) is not int or world_deadline_ns <= epoch_ns
        ):
            raise ValueError("world deadline must be after the bound World epoch")
        self.deadline_ns = (
            None if world_deadline_ns is None else world_deadline_ns - epoch_ns
        )
        self.termination = None
        self._deadline_pending = False
        self.deadline_supported = False
        self.roles = dict(participant_roles)
        self._participant_cuts = {}
        self._participant_waits = tuple(
            Wait(Source.CHILD, child=f"{role}:{identity}")
            for identity, role in self.roles.items()
        )
        self._passive_waits = (Wait(Source.PASSIVE),)
        if type(world_resolution_ns) is not int or world_resolution_ns < 1:
            raise ValueError("World resolution must be an explicit positive duration")
        self.world_resolution_ns = world_resolution_ns
        self._world_cut_ns = None
        self.world_settlements = 0
        self.unchanged_world_cuts = 0
        self.paced_world_deferrals = 0
        self.discrete_world_deferrals = 0
        self._host_now = host_monotonic_ns
        self._opened_host_ns = self._host_now()
        self.now_ns = 0
        self.messages = Counter()
        self.trace = deque(maxlen=128)
        self.grants = 0
        self.grant_sources = Counter()
        self.grant_delta_bins = Counter()
        self.barriers = 0
        self._seq = 0
        self._participants: set[Participant] = set()
        self._operations: dict[str, Activity] = {}
        self._world_operations: set[str] = set()
        self._world_admissions: dict[str, asyncio.Event] = {}
        self._world_refresh_pending = False
        self._retired_operations: set[str] = set()
        self._atomic_operations: set[str] = set()
        self._changed = asyncio.Event()
        self._released = asyncio.Event()
        self._released.set()
        self._drive_task = None
        self._failure = None
        self._closed = False
        self._settling = False
        self._pending_native = []
        # One continuous host-monotonic baseline. RPCs, Actor settlement and
        # native scheduling consume real time too; changing wait eligibility
        # must never discard that elapsed time.
        self._pace_anchor = (0, self._host_now())
        self.fast_forward_ns = 0
        self._authority = ExecutionAuthority(self._tree())
        self._revision = 0
        self._profile_time = profile_time
        self._profile_at = self._host_now()
        self._profile_state = "participants_missing"
        self._profile_stage = None
        self.phase_host_ns = Counter()
        self.phase_transitions = Counter()
        self.call_host_ns = Counter()
        self.call_counts = Counter()
        self._drive_decisions = Counter()
        self._last_drive_decision = None

    def _profile(self, stage=None):
        if not self._profile_time:
            return
        if stage is not None:
            self._profile_stage = stage or None
        reasons = set()
        if self._closed:
            reasons.add("closed")
        elif self._failure is not None:
            reasons.add("failed")
        elif self._profile_stage is not None:
            reasons.add(self._profile_stage)
        else:
            if len(self._participants) != len(self.roles):
                reasons.add("participants_missing")
            for peer in self._participants:
                if peer.identity is None or not peer.connected:
                    reasons.add("participants_missing")
                elif self.roles[peer.identity] == "kernel":
                    if not peer.waiting or not peer.wait_flags & 1:
                        reasons.add("kernel_cpu")
                    if peer.wait_flags & 2:
                        reasons.add("kernel_external")
                    if peer.wait_flags & 4:
                        reasons.add("kernel_unknown")
                elif not peer.waiting:
                    reasons.add("device_execution")
            if self._operations:
                reasons.add("host_operation")
        state = "+".join(sorted(reasons)) or "native_parked"
        if state == self._profile_state:
            return
        now = self._host_now()
        self.phase_host_ns[self._profile_state] += now - self._profile_at
        if state != self._profile_state:
            self.phase_transitions[state] += 1
        self._profile_at, self._profile_state = now, state

    def _call_profile(self, name, started):
        if self._profile_time:
            self.call_host_ns[name] += self._host_now() - started
            self.call_counts[name] += 1

    def diagnostics(self):
        """Read-only controller evidence, including after a fail-stop."""
        phases = dict(self.phase_host_ns)
        if self._profile_time:
            phases[self._profile_state] = (
                phases.get(self._profile_state, 0) + self._host_now() - self._profile_at
            )
        try:
            _, authority = self._authority.inspect()
            authority_diagnostics = {
                "may_jump": authority.may_jump,
                "deadline_ns": authority.deadline_ns,
                "blocked_by": list(authority.blocked_by),
            }
        except Exception as error:
            # Failure evidence must remain readable after the admission fence
            # itself has stopped.
            authority_diagnostics = {
                "status": "unavailable",
                "error": str(error),
            }
        return {
            "now_ns": self.now_ns,
            "termination": self.termination,
            "world_deadline_ns": self.deadline_ns,
            "realtime_ns": self.realtime_ns(),
            "fast_forward_ns": self.fast_forward_ns,
            "host_elapsed_ns": self._host_now() - self._opened_host_ns,
            "closed": self._closed,
            "settling": self._settling,
            "failure": str(self._failure) if self._failure is not None else None,
            "world_cut_ns": self._world_cut_ns,
            "world_lag_ns": (
                self.now_ns - self._world_cut_ns
                if self._world_cut_ns is not None
                else None
            ),
            "world_settlements": self.world_settlements,
            "world_refresh_pending": self._world_refresh_pending,
            "world_admissions": sorted(self._world_admissions),
            "unchanged_world_cuts": self.unchanged_world_cuts,
            "paced_world_deferrals": self.paced_world_deferrals,
            "discrete_world_deferrals": self.discrete_world_deferrals,
            "grants": self.grants,
            "grant_sources": dict(self.grant_sources),
            "grant_delta_bins": dict(self.grant_delta_bins),
            "profile": {
                "enabled": self._profile_time,
                "phase_host_ns": phases,
                "phase_transitions": dict(self.phase_transitions),
                "call_host_ns": dict(self.call_host_ns),
                "call_counts": dict(self.call_counts),
            },
            "participants": [
                {
                    "identity": peer.identity,
                    "waiting": peer.waiting,
                    "wait_flags": peer.wait_flags,
                    "requested_ns": peer.requested_ns,
                    "connected": peer.connected,
                }
                for peer in self._participants
            ],
            "operations": {
                identity: activity.value
                for identity, activity in self._operations.items()
            },
            "authority": authority_diagnostics,
            "blockers": self._blockers(),
            "drive_decisions": dict(self._drive_decisions),
            "last_drive_decision": self._last_drive_decision,
            "trace": list(self.trace),
        }

    def _record_decision(
        self,
        *,
        boundary,
        target,
        cut,
        may_jump,
        settlement,
        reason,
    ):
        # Keep this bounded. Per-cut decisions stay in counters; the complete
        # object is only the most recent decision for immediate triage.
        self._drive_decisions[reason] += 1
        self._last_drive_decision = {
            "at_ns": self.now_ns,
            "boundary_ns": boundary,
            "native_target_ns": target,
            "cut_ns": cut,
            "may_jump": may_jump,
            "blocked_by": self._blockers(),
            "settlement": settlement,
            "reason": reason,
            "host_monotonic_ns": self._host_now(),
        }

    def _blockers(self):
        blockers = []
        for peer in self._participants:
            if peer.identity is None or not peer.connected:
                blockers.append("participant_missing")
                continue
            role = self.roles[peer.identity]
            if not peer.waiting:
                blockers.append(
                    f"{role}:{peer.identity}:cpu"
                    if role == "kernel"
                    else f"device:{peer.identity}:execution"
                )
                continue
            if role == "kernel":
                if not peer.wait_flags & 1:
                    blockers.append(f"kernel:{peer.identity}:cpu")
                if peer.wait_flags & 2:
                    blockers.append(f"kernel:{peer.identity}:external")
                if peer.wait_flags & 4:
                    blockers.append(f"kernel:{peer.identity}:unknown")
        blockers.extend(
            "host:" + identity
            for identity, activity in self._operations.items()
            if activity is not Activity.COMPLETE
        )
        return sorted(blockers)

    def _tree(self):
        peers = {peer.identity: peer for peer in self._participants}
        children = []
        for identity, role in self.roles.items():
            peer = peers.get(identity)
            name = f"{role}:{identity}"
            if peer is None or not peer.connected:
                signature = None
            elif not peer.waiting or (role == "kernel" and not peer.wait_flags & 1):
                signature = (Activity.RUNNABLE,)
            else:
                signature = (Activity.WAITING, peer.requested_ns, peer.wait_flags)
            cached = self._participant_cuts.get(identity)
            if cached is not None and cached[0] == signature:
                children.append(cached[1])
                continue
            if signature is None:
                owner = Owner(name, Activity.WAITING, (Wait(Source.UNKNOWN),))
            elif signature[0] is Activity.RUNNABLE:
                owner = Owner(name, Activity.RUNNABLE)
            else:
                waits = [
                    Wait(Source.PASSIVE)
                    if peer.requested_ns == NO_EVENT
                    else Wait(Source.VIRTUAL, peer.requested_ns)
                ]
                if role == "kernel" and peer.wait_flags & 2:
                    waits.append(Wait(Source.EXTERNAL))
                if role == "kernel" and peer.wait_flags & 4:
                    waits.append(Wait(Source.UNKNOWN))
                owner = Owner(name, Activity.WAITING, tuple(waits))
            # Cache only the fixed native participants, keyed by every field
            # used in the reduction. Host operation lifetimes remain uncached.
            self._participant_cuts[identity] = (signature, owner)
            children.append(owner)
        children.extend(
            Owner("host:" + key, value) for key, value in self._operations.items()
        )
        return Owner(
            "native-execution",
            Activity.WAITING,
            self._passive_waits
            + self._participant_waits
            + tuple(
                Wait(Source.CHILD, child="host:" + identity)
                for identity, activity in self._operations.items()
                if activity is not Activity.COMPLETE
            ),
            tuple(children),
        )

    def _publish(self):
        self._authority.publish(self._tree(), revision=self._revision)
        self._revision += 1
        self._profile()

    def operation(
        self,
        identity: str,
        *,
        atomic: bool = False,
        fresh_world: bool = True,
    ) -> Operation:
        """Synchronously register native ingress, then await actual admission.

        Call this at the owning runtime's enqueue boundary, before spawning a
        consumer or exposing bytes. Do not derive it from delayed transcripts.
        """
        self._healthy()
        if (
            not isinstance(identity, str)
            or not identity
            or identity in self._operations
            or identity in self._retired_operations
        ):
            raise ValueError("native operation needs a unique lifetime identity")
        self._operations[identity] = Activity.RUNNABLE
        if fresh_world:
            self._world_operations.add(identity)
        if atomic:
            self._atomic_operations.add(identity)
        admission = asyncio.Event()
        participants = tuple(self._participants)
        connected = len(participants) == len(self.roles) and all(
            peer.identity is not None and peer.connected for peer in participants
        )
        stale_world = (
            self._world_cut_ns or 0
        ) // self.world_resolution_ns != self.now_ns // self.world_resolution_ns
        if (
            fresh_world
            and connected
            and (stale_world or all(peer.waiting for peer in participants))
        ):
            # Park only this World consumer. Native transport must still be
            # able to return its RUN and reach WAIT before current-cut
            # materialization; a global admission fence here would deadlock it.
            self._world_admissions[identity] = admission
        else:
            admission.set()
        self._publish()
        self._kick()
        return Operation(self, identity, admission)

    def _retire(self, identity):
        if identity in self._world_operations:
            # The admitted operation may have registered a new business timer
            # after its pre-entry settlement. Refresh the private WorldPort's
            # cached boundary before any subsequent lazy native progress.
            self._world_refresh_pending = True
        self._operations[identity] = Activity.COMPLETE
        self._publish()  # The authority observes completion before removal.
        del self._operations[identity]
        self._world_operations.discard(identity)
        self._world_admissions.pop(identity, None)
        self._atomic_operations.discard(identity)
        self._retired_operations.add(identity)
        self._publish()
        self._kick()

    def _count_grant(self, peer, delta, *, discrete):
        # Diagnostics only: these counters never participate in admission.
        role = self.roles[peer.identity]
        source = (
            "device"
            if role == "device"
            else "kernel_unknown"
            if peer.wait_flags & 4
            else "kernel_external"
            if peer.wait_flags & 2
            else "kernel_parked"
            if peer.wait_flags & 1
            else "kernel_cpu"
        )
        self.grant_sources[("discrete:" if discrete else "paced:") + source] += 1
        bucket = next(
            (
                label
                for limit, label in (
                    (1, "zero"),
                    (1_000, "under_1us"),
                    (1_000_000, "under_1ms"),
                    (100_000_000, "under_100ms"),
                    (1_000_000_000, "under_1s"),
                )
                if delta < limit
            ),
            "at_least_1s",
        )
        self.grant_delta_bins[bucket] += 1

    def _healthy(self):
        if self._closed:
            raise CalendarClosedError("native time runtime is closed")
        if self._failure is not None:
            raise RuntimeError("native time runtime has failed") from self._failure

    def realtime_ns(self):
        virtual, host = self._pace_anchor
        return virtual + self._host_now() - host + self.fast_forward_ns

    def fail(self, error: Exception):
        """A lost native execution owner cannot be removed to permit a jump."""
        if self._failure is None:
            self._failure = error
            self._profile()
            logging.getLogger(__name__).error(
                "Native calendar failed at %d ns: %s",
                self.now_ns,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )
        self._released.set()
        for admission in self._world_admissions.values():
            admission.set()
        self._changed.set()
        for peer in tuple(self._participants):
            peer.writer.close()

    def _send(self, participant, op, seq, time_ns=0):
        self.trace.append(
            ("send", participant.identity, int(op), seq, time_ns, self.now_ns)
        )
        participant.writer.write(MESSAGE.pack(op, seq, time_ns))

    def _kick(self):
        self._changed.set()
        if not self._closed and (self._drive_task is None or self._drive_task.done()):
            self._drive_task = asyncio.create_task(self._drive())

    def _kernel_flags(self, participant, flags):
        if self.roles[participant.identity] == "kernel":
            if flags & ~7:
                raise RuntimeError(
                    "kernel does not provide the current native wait-source contract"
                )
            participant.wait_flags = flags

    def handle(self, participant, op: int, seq: int, time_ns: int):
        self._healthy()
        self.trace.append(
            ("receive", participant.identity, op, seq, time_ns, self.now_ns)
        )
        op = Op(op)
        self.messages[op.name] += 1
        if op == Op.ACK:
            kind = participant.outstanding.pop(seq, None)
            if kind is None:
                raise RuntimeError("unknown external-calendar acknowledgement")
            if kind == "barrier":
                self._kernel_flags(participant, time_ns)
            elif kind == "run":
                participant.reported_ns = max(
                    participant.reported_ns, participant.run_ns
                )
            elif kind == "deadline":
                if time_ns != self.deadline_ns:
                    raise RuntimeError(
                        "kernel did not acknowledge the exact world deadline"
                    )
            elif kind == "deadline_capability":
                if time_ns != 1000:
                    raise RuntimeError("kernel lacks the evaluated-user deadline fence")
                self.deadline_supported = True
            self._changed.set()
            return
        if participant.identity is None:
            if op != Op.START or time_ns not in self.roles:
                raise RuntimeError("unexpected time participant start")
            if any(
                peer is not participant and peer.identity == time_ns
                for peer in self._participants
            ):
                raise RuntimeError("duplicate time participant identity")
            participant.identity = time_ns
            self._send(participant, Op.ACK, seq)
            if self.deadline_ns is not None and self.roles[time_ns] == "kernel":
                self._seq += 1
                participant.outstanding[self._seq] = "deadline_capability"
                self._send(participant, Op.DEADLINE_CAPABILITY, self._seq)
            self._publish()
            return
        if op == Op.REQUEST:
            if time_ns < self.now_ns:
                # A parked owner's GET/REQUEST pair can cross a grant to
                # itself or another device. Its event expires at the current
                # cut, never at an old time. A runnable owner, or a timestamp
                # older than that owner's last observation, is still invalid.
                if (
                    not (
                        participant.waiting or "run" in participant.outstanding.values()
                    )
                    or time_ns < participant.reported_ns
                ):
                    raise RuntimeError(
                        "participant requested time before the admitted cut"
                    )
                time_ns = self.now_ns
            if self._settling:
                # The caller is parked awaiting this ACK. A new I/O event
                # belongs to the actual committed cut, which the World may
                # choose earlier than the reserved upper bound.
                self._pending_native.append((participant, op, seq, time_ns))
                return
            participant.requested_ns = time_ns
        elif op == Op.WAIT:
            if participant.waiting or participant.requested_ns is None:
                raise RuntimeError("participant yielded without a pending deadline")
            self._kernel_flags(participant, time_ns)
            participant.waiting = True
        elif op == Op.GET:
            if self._settling:
                # The proposed upper bound is not yet a committed World cut.
                # The real native caller remains parked in its ACK read.
                self._pending_native.append((participant, op, seq, time_ns))
            else:
                participant.reported_ns = self.now_ns
                self._send(participant, Op.ACK, seq, self.now_ns)
            return
        elif op == Op.GET_TOD:
            self._send(participant, Op.ACK, seq, self.epoch_ns)
            return
        elif op == Op.UPDATE:
            if time_ns != self.now_ns:
                raise RuntimeError("participant propagated an ungranted instant")
        else:
            # No socket-lifetime/packet-derived hold protocol or free running.
            raise RuntimeError(f"unsupported time participant operation {op.name}")
        self._publish()
        self._send(participant, Op.ACK, seq)
        self._kick()

    async def _native_barrier(self):
        """Ask the *parked native participants* for a post-commit cut."""
        self._profile("barrier")
        started = self._host_now()
        peers = tuple(self._participants)
        for peer in peers:
            self._seq += 1
            peer.outstanding[self._seq] = "barrier"
            # Only the kernel consumes this host pacing hint to arm its CPU
            # alarm. Guest clocks still read exclusively the authorized RUN.
            hint = (
                self.realtime_ns()
                if self.roles[peer.identity] == "kernel"
                else self.now_ns
            )
            self._send(peer, Op.BROADCAST, self._seq, hint)
        for peer in peers:
            await peer.writer.drain()
        while any("barrier" in peer.outstanding.values() for peer in peers):
            self._changed.clear()
            if self._closed:
                return
            if any(not peer.connected for peer in peers):
                raise RuntimeError("native participant disappeared during handoff")
            await self._changed.wait()
        self.barriers += 1
        self._call_profile("barrier", started)
        self._profile("")
        self._publish()

    async def _drive(self):
        try:
            while not self._closed:
                self._healthy()
                participants = tuple(self._participants)
                if len(participants) != len(self.roles) or any(
                    peer.identity is None or not peer.waiting or not peer.connected
                    for peer in participants
                ):
                    return
                candidates = [p for p in participants if p.requested_ns != NO_EVENT]
                peer = (
                    min(candidates, key=lambda p: (p.requested_ns, p.identity))
                    if candidates
                    else None
                )
                target = peer.requested_ns if peer is not None else None
                before_read = self._revision
                boundary = (
                    None if self.termination is not None else await self.next_event()
                )
                if self.deadline_ns is not None and self.termination is None:
                    boundary = (
                        self.deadline_ns
                        if boundary is None
                        else min(boundary, self.deadline_ns)
                    )
                if self._closed:
                    return
                if before_read != self._revision:
                    continue
                if boundary is not None and boundary < self.now_ns:
                    if (
                        boundary // self.world_resolution_ns
                        != self.now_ns // self.world_resolution_ns
                    ):
                        raise RuntimeError(
                            "World event was missed before the current native cut"
                        )
                    boundary = self.now_ns
                revision, assessment = self._authority.inspect()
                # A passive computer with no cached deadline still lives in
                # real time. Periodic native probes discover newly queued
                # external events; absence of a deadline never means an
                # infinite jump.
                may_jump = (
                    self.termination is None
                    and assessment.may_jump
                    and (target is not None or boundary is not None)
                )
                world_only = boundary is not None and (
                    target is None or boundary < target
                )
                cut = boundary if world_only else target
                admission_waiting = bool(self._world_admissions)
                refresh_waiting = self._world_refresh_pending
                if admission_waiting or refresh_waiting:
                    # Fresh ingress already owns this instant. In particular,
                    # an atomic device registration forbids any positive cut
                    # until it returns; waiting for the next paced tick would
                    # deadlock its admission against its own atomic fence.
                    cut = self.now_ns
                elif not may_jump:
                    # An external read can have no native deadline, or one
                    # many minutes away. Keep guest time causally aligned with
                    # host time so an I/O completion cannot arrive at a stale
                    # virtual instant. World settlement remains lazy below.
                    quantum = max(self.world_resolution_ns, 1_000_000_000)
                    tick = (self.now_ns // quantum + 1) * quantum
                    cut = tick if cut is None else min(cut, tick)
                if cut > self.now_ns and any(
                    self._operations[identity] is Activity.RUNNABLE
                    for identity in self._atomic_operations
                ):
                    # A native device is between observing readiness and
                    # registering its event. Even a paced tick would strand
                    # that event behind the newly committed instant.
                    return
                deadline_due = (
                    self.deadline_ns is not None
                    and self.termination is None
                    and cut >= self.deadline_ns
                )
                if deadline_due and self._world_operations:
                    # Finish ingress admitted before the cut. No in-flight
                    # product mutation may cross the terminal settlement.
                    return
                realtime_before = self.realtime_ns()
                if may_jump:
                    ceiling = None
                else:
                    ceiling = realtime_before
                    if cut > ceiling:
                        self._changed.clear()
                        try:
                            await asyncio.wait_for(
                                self._changed.wait(), (cut - ceiling) / 1e9
                            )
                        except TimeoutError:
                            pass
                        continue
                permit = self._authority.reserve(
                    revision=revision, next_world_ns=cut, realtime_ceiling_ns=ceiling
                )
                if permit is None:
                    return
                self._released.clear()
                self._settling = True
                world_due = boundary is not None and boundary <= cut
                same_resolution = (
                    self._world_cut_ns is not None
                    and self._world_cut_ns // self.world_resolution_ns
                    == cut // self.world_resolution_ns
                )
                # Native deadlines include OS housekeeping and application
                # heartbeats, not just the user's sleep. Each must receive its
                # real RUN, but crossing a World clock second does not create a
                # business event. Materialize World only at its next boundary
                # or for an admitted World consumer, in both paced and discrete
                # mode. The latter still requires every native owner to prove
                # its wait: external/unknown work never gains jump permission.
                host_needs_world = (
                    admission_waiting
                    or refresh_waiting
                    or (bool(self._world_operations) and not same_resolution)
                )
                unchanged = self.termination is not None or (
                    not world_due and not host_needs_world
                )
                if self.termination is not None:
                    self._world_refresh_pending = False
                if unchanged:
                    # No World observer or event can see the deferred interval.
                    # Its event boundary remains valid until a World operation
                    # returns; that return forces a current-cut refresh before
                    # another native grant can use the cached boundary.
                    self.unchanged_world_cuts += 1
                    if not may_jump:
                        self.paced_world_deferrals += 1
                    else:
                        self.discrete_world_deferrals += 1
                    actual = cut
                else:
                    self._world_refresh_pending = False
                    started = self._host_now()
                    self._profile("world_settlement")
                    try:
                        # Guest time may have advanced lazily beyond the last
                        # World commit. Settlement must resume from that commit,
                        # not require the Engine to accept already-skipped
                        # business seconds as a pre-settled minimum.
                        world_cut = (
                            self._world_cut_ns if self._world_cut_ns is not None else 0
                        )
                        minimum = (
                            self.now_ns
                            if world_cut // self.world_resolution_ns
                            == self.now_ns // self.world_resolution_ns
                            else world_cut
                        )
                        actual = await self.settle(cut, minimum)
                    except BaseException:
                        self._authority.finish(permit, committed=False)
                        raise
                    finally:
                        self._call_profile("world_settlement", started)
                        self._profile("")
                    self._world_cut_ns = actual
                    self.world_settlements += 1
                if unchanged:
                    decision = (
                        "PACED_WORLD_DEFERRED"
                        if not may_jump
                        else "DISCRETE_WORLD_DEFERRED"
                    )
                elif world_due:
                    decision = "WORLD_BOUNDARY_SETTLED"
                else:
                    decision = "HOST_OPERATION_SETTLED"
                self._record_decision(
                    boundary=boundary,
                    target=target,
                    cut=actual,
                    may_jump=may_jump,
                    settlement=not unchanged,
                    reason=decision,
                )
                previous_ns = self.now_ns
                self.now_ns, self._revision = self._authority.finish(
                    permit, committed=True, actual_ns=actual
                )
                if may_jump:
                    # Charge only the discrete advance beyond the real-time
                    # target at admission. Preserve host time spent settling
                    # that cut, including a causal Actor decision.
                    self.fast_forward_ns += max(0, actual - realtime_before)
                self._settling = False
                pending, self._pending_native = self._pending_native, []
                for waiting_peer, operation, sequence, requested in pending:
                    if operation == Op.REQUEST:
                        requested = max(requested, self.now_ns)
                    self.handle(waiting_peer, operation, sequence, requested)
                if self._closed:
                    return
                self._healthy()
                if (
                    self.deadline_ns is not None
                    and self.termination is None
                    and actual == self.deadline_ns
                ):
                    await self._terminate_at_deadline()
                if unchanged:
                    # This path has not yielded since reservation: the native
                    # WAIT cut is still current, and no World event could have
                    # been published by a skipped callback.
                    self._publish()
                else:
                    await self._native_barrier()
                if self._closed:
                    return
                self._released.set()
                admissions, self._world_admissions = self._world_admissions, {}
                for admission in admissions.values():
                    admission.set()
                if admissions:
                    # Let newly admitted work observe this cut before another
                    # paced tick. A live non-atomic owner may then keep pacing.
                    await asyncio.sleep(0)
                if target is None or actual < target:
                    continue
                if peer.requested_ns != target:
                    continue
                peer.requested_ns = None
                peer.waiting = False
                self._publish()
                self._seq += 1
                peer.outstanding[self._seq] = "run"
                peer.run_ns = actual
                self.grants += 1
                self._count_grant(peer, actual - previous_ns, discrete=may_jump)
                self._send(peer, Op.RUN, self._seq, actual)
                await peer.writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.fail(error)

    async def _terminate_at_deadline(self):
        """Fence evaluated users inside the parked kernel before another RUN.

        Native housekeeping continues to produce authentic exit/fsync/freeze
        receipts. It cannot admit another business cut or evaluated instruction.
        """
        self._deadline_pending = True
        kernels = [p for p in self._participants if self.roles[p.identity] == "kernel"]
        if len(kernels) != 1:
            raise RuntimeError("world deadline requires one owned native kernel")
        kernel = kernels[0]
        self._seq += 1
        kernel.outstanding[self._seq] = "deadline"
        self._send(kernel, Op.WORLD_DEADLINE, self._seq, self.deadline_ns)
        await kernel.writer.drain()
        while "deadline" in kernel.outstanding.values():
            self._changed.clear()
            if not kernel.connected or self._closed:
                raise RuntimeError("kernel disappeared during world deadline fence")
            await self._changed.wait()
        self.termination = {
            "reason": "world_deadline",
            "world_time_ns": self.epoch_ns + self.deadline_ns,
            "relative_ns": self.deadline_ns,
        }
        # Return from the interrupted OS timer at this exact cut. Evaluated
        # users remain stopped until trusted timeout cleanup kills their work.
        kernel.requested_ns = self.now_ns

    def require_business_open(self):
        if self._deadline_pending or self.termination is not None:
            raise RuntimeError("task world deadline reached")

    async def serve(self, reader, writer):
        participant = Participant(writer)
        self._participants.add(participant)
        try:
            while not self._closed:
                try:
                    data = await reader.readexactly(MESSAGE.size)
                except asyncio.IncompleteReadError as error:
                    if self._closed:
                        return
                    if self._failure is not None:
                        raise self._failure
                    if error.partial:
                        raise RuntimeError(
                            "truncated time participant message"
                        ) from error
                    return
                # Teardown revokes admission before closing native sockets.
                # A final buffered ACK belongs to the retired connection, not
                # to a new protocol failure or a fresh World operation.
                if self._closed:
                    return
                self.handle(participant, *MESSAGE.unpack(data))
                await writer.drain()
        except Exception as error:
            self.fail(error)
            raise
        finally:
            # A missing owner cannot silently cease contributing to eligibility.
            participant.connected = False
            if not self._closed and self._failure is None:
                self._publish()
            self._changed.set()
            writer.close()
            await writer.wait_closed()

    async def close(self):
        self._closed = True
        self._profile()
        self._changed.set()
        self._released.set()
        for admission in self._world_admissions.values():
            admission.set()
        if self._drive_task is not None:
            # Settlement owns a real worker thread. Wait for that admitted cut
            # to finish; cancelling its asyncio wrapper would orphan a commit.
            await self._drive_task
