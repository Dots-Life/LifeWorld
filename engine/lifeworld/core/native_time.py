"""Single native clock owner, absolute cuts, and durable retry identities.

Only the trusted native provider uses this port. A requested cut is an upper
bound: the World can stop earlier at a newly inserted business event. This
never asserts that a guest timer or file descriptor is ready.
"""

from copy import deepcopy
from datetime import datetime, timezone
import re

from .clock import MODE_FROZEN

NS = 1_000_000_000
MAX_NS = (1 << 63) - 1
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}")


class NativeTimeError(ValueError):
    def __init__(self, message, *, conflict=False):
        super().__init__(message)
        self.status = 409 if conflict else 400
        self.code = "native_time_conflict" if conflict else "native_time_invalid"


def _identity(value):
    if type(value) is not str or _IDENTITY.fullmatch(value) is None:
        raise NativeTimeError("native run_id must be a stable nonempty identity")
    return value


def _integer(value, label, *, minimum=0, maximum=MAX_NS):
    if type(value) is not int or not minimum <= value <= maximum:
        raise NativeTimeError(f"invalid native {label}")
    return value


def validate_native_clock(value, *, world_sec):
    if value is None:
        return None
    if type(value) is not dict or set(value) != {
        "run_id",
        "origin_world_sec",
        "relative_ns",
        "request_sequence",
        "last_bound_ns",
        "last_minimum_ns",
        "settled_commit_seq",
    }:
        raise NativeTimeError("invalid current native clock owner fields")
    _identity(value["run_id"])
    for key in ("origin_world_sec", "relative_ns", "request_sequence"):
        _integer(value[key], key)
    _integer(value["settled_commit_seq"], "settled_commit_seq", minimum=-1)
    if value["request_sequence"] == 0:
        if (
            value["relative_ns"] != 0
            or value["last_bound_ns"] is not None
            or value["last_minimum_ns"] is not None
        ):
            raise NativeTimeError(
                "unadvanced native clock cannot claim a settled request"
            )
    else:
        _integer(value["last_bound_ns"], "last_bound_ns", minimum=value["relative_ns"])
        _integer(
            value["last_minimum_ns"], "last_minimum_ns", maximum=value["relative_ns"]
        )
    if value["origin_world_sec"] + value["relative_ns"] // NS != world_sec:
        raise NativeTimeError("native clock cut differs from World time")
    return deepcopy(value)


class NativeWorldTime:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.world = coordinator.world
        self.last_settlement_requires_save = False

    def _owner(self, run_id):
        _identity(run_id)
        self.world.kernel.ensure_healthy()
        owner = self.world.native_clock
        if owner is None or owner["run_id"] != run_id:
            raise NativeTimeError(
                "native clock is not bound to this run", conflict=True
            )
        if self.world.clock.mode != MODE_FROZEN:
            raise RuntimeError("native World has another active clock source")
        return owner

    def _pending_actor(self):
        actor = self.world.actor_runtime
        return actor is not None and actor.has_pending_inference()

    def _settle_current(self, *, already_settled=False):
        """Internal current-moment drain; caller owns the lifecycle lock."""
        target = self.world.clock.seconds()
        while True:
            if not already_settled:
                self.world.settle_until(target)
            already_settled = False
            if not self._pending_actor():
                if self.world.native_clock is not None:
                    self.world.native_clock["settled_commit_seq"] = (
                        self.world.kernel.event_store.position
                    )
                return
            if not self.world.actor_runtime.wait_for_pending_inference():
                raise RuntimeError("pending Actor work has no owned inference")

    def settle_current(self, *, already_settled=False):
        """Finish current effects/inference; never advance to a future event."""
        with self.coordinator.lifecycle("native:settle-current"):
            return self._settle_current(already_settled=already_settled)

    def _view(self, owner):
        next_sec = self.world.next_event_sec()
        due_sec = self.world.kernel.next_due_sec()
        if (
            self._pending_actor()
            or self.world.kernel.event_store.position != owner["settled_commit_seq"]
            # Trusted observation/effect producers can enqueue current work
            # without a Kernel commit. next_event_sec() only reports future
            # moments, so inspect due work before skipping the current pass.
            or (due_sec is not None and due_sec <= self.world.clock.seconds())
            or self.world.async_queue.has_due(self.world.clock.seconds())
        ):
            next_ns = owner["relative_ns"]
        else:
            next_ns = (
                None
                if next_sec is None
                else (next_sec - owner["origin_world_sec"]) * NS
            )
        epoch = self.world.clock.epoch.astimezone(timezone.utc) - datetime(
            1970, 1, 1, tzinfo=timezone.utc
        )
        epoch_ns = (epoch.days * 86400 + epoch.seconds) * NS + epoch.microseconds * 1000
        return {
            "run_id": owner["run_id"],
            "epoch_ns": epoch_ns + owner["origin_world_sec"] * NS,
            "relative_ns": owner["relative_ns"],
            "request_sequence": owner["request_sequence"],
            "resolution_ns": NS,
            "next_event_ns": next_ns,
        }

    def bind(self, run_id):
        _identity(run_id)
        with self.coordinator.lifecycle("native:bind"):
            self.world.kernel.ensure_healthy()
            if self.world.native_clock is not None:
                return self._view(self._owner(run_id))
            # An explicit development preview may transfer its running clock
            # to the native provider. Formal Engines begin frozen already.
            self.world.clock.freeze()
            self.settle_current()
            self.world.native_clock = {
                "run_id": run_id,
                "origin_world_sec": self.world.clock.seconds(),
                "relative_ns": 0,
                "request_sequence": 0,
                "last_bound_ns": None,
                "last_minimum_ns": None,
                "settled_commit_seq": self.world.kernel.event_store.position,
            }
            return self._view(self.world.native_clock)

    def state(self, run_id):
        with self.coordinator.lifecycle("native:state"):
            return self._view(self._owner(run_id))

    def settle(self, run_id, *, request_sequence, minimum_ns, relative_ns):
        _integer(request_sequence, "request_sequence", minimum=1)
        _integer(minimum_ns, "minimum_ns")
        _integer(relative_ns, "relative_ns", minimum=minimum_ns)
        with self.coordinator.lifecycle("native:settle"):
            self.last_settlement_requires_save = False
            owner = self._owner(run_id)
            if request_sequence == owner["request_sequence"]:
                if (
                    relative_ns != owner["last_bound_ns"]
                    or minimum_ns != owner["last_minimum_ns"]
                ):
                    raise NativeTimeError(
                        "settlement identity reused with another bound", conflict=True
                    )
                return self._view(owner)
            if request_sequence != owner["request_sequence"] + 1:
                raise NativeTimeError(
                    "settlement request_sequence is not contiguous", conflict=True
                )
            if minimum_ns < owner["relative_ns"]:
                raise NativeTimeError(
                    "native time cannot move backwards", conflict=True
                )
            if minimum_ns // NS != owner["relative_ns"] // NS:
                raise NativeTimeError(
                    "minimum crosses uncommitted World seconds", conflict=True
                )
            boundary = self._view(owner)["next_event_ns"]
            cut_ns = relative_ns if boundary is None else min(relative_ns, boundary)
            cut_ns = max(minimum_ns, cut_ns)
            target = owner["origin_world_sec"] + cut_ns // NS
            before_commit_seq = self.world.kernel.event_store.position
            before_actor_revision = (
                self.world.actor_runtime.persistence_revision
                if self.world.actor_runtime is not None
                else -1
            )
            # This lock is retained across current-moment inference: no other
            # lifecycle can observe or persist a half-completed native cut.
            try:
                revisit_current = (
                    boundary is not None and boundary <= owner["relative_ns"]
                )
                resolved = self.world.settle_until(
                    target, revisit_current=revisit_current
                )
                # We already settled the requested target above.  Avoid a
                # second lifecycle sample and only re-enter World settlement
                # if the Actor inference wait below actually remains pending.
                self._settle_current(already_settled=True)
                if (
                    self.world.clock.seconds() != target
                    or self.world._settled_to != target
                ):
                    raise RuntimeError("World did not settle the native cut")
            except Exception as error:
                raise self.world.kernel.fail_stop(
                    "native_time_settlement_failed", "native_settlement", exc=error
                ) from error
            # Delayed projections and outbox deliveries can change owners
            # without a new commit or Actor revision. Preserve every reached
            # World event boundary, including a current-moment revisit.
            self.last_settlement_requires_save = (
                boundary is not None and cut_ns >= boundary
            ) or bool(resolved) or (
                self.world.kernel.event_store.position != before_commit_seq
                or (
                    self.world.actor_runtime is not None
                    and self.world.actor_runtime.persistence_revision
                    != before_actor_revision
                )
            )
            self.world.native_clock = {
                **owner,
                "relative_ns": cut_ns,
                "request_sequence": request_sequence,
                "last_bound_ns": relative_ns,
                "last_minimum_ns": minimum_ns,
                "settled_commit_seq": self.world.kernel.event_store.position,
            }
            return self._view(self.world.native_clock)
