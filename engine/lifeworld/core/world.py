"""World — the top-level orchestrator that wires everything together.

The World owns the clock, RNG, event bus, all systems, and all apps. It exposes:

- ``register_system`` / ``register_app`` to assemble the world.
- ``snapshot()`` / ``restore()`` to freeze (benchmark) or fork (training) the
  entire world state to/from a plain dict (JSON-serializable, persisted via
  storage.py).
- ``get_system`` / ``get_app`` accessors shared with systems and apps through
  the WorldContext.
- ``sync()`` settles wall time; ``settle_until()`` serves the trusted
  ordinary-sleep bridge.

Time. ``settle_until`` visits each scheduled moment in order and completes its
Actor decisions and effects before advancing to a later moment. The native
clock owner selects and durably confirms one earliest causal boundary at a time;
it never exposes a requested endpoint before intermediate events commit.
Application requests synchronize current effects without advancing native time.

WorldContext is the small handle passed to every system and app so they can
reach the bus, clock, rng, and each other — without importing the World class
(avoiding circular imports).
"""

from __future__ import annotations

from typing import Any
from copy import deepcopy

from .async_actions import AsyncActionQueue, PendingAction
from .base_app import BaseApp
from .base_system import BaseSystem
from .business_truth import BusinessTruthRegistry
from .clock import DEFAULT_TIMEZONE, MODE_FROZEN, WorldClock
from .event_bus import EventBus
from .events import ENGINE_VERSION, Event
from .state_cut import WORLD_SNAPSHOT_FIELDS
from .event_contracts import build_builtin_event_registry
from .rng import DeterministicRNG
from ..kernel import KernelRuntime, WorldFaultedError


class WorldContext:
    """Handle passed to systems and apps for accessing shared world services."""

    def __init__(
        self,
        bus: EventBus,
        clock: WorldClock,
        rng: DeterministicRNG,
        async_queue: AsyncActionQueue | None = None,
    ):
        self.bus = bus
        self.clock = clock
        self.rng = rng
        self.async_queue: AsyncActionQueue = async_queue or AsyncActionQueue()
        self._systems: dict[str, BaseSystem] = {}
        self._apps: dict[str, BaseApp] = {}
        self.current_user: str = ""
        self.current_user_name: str = ""
        self.actor_runtime = None
        self.documents = None
        self.personal_devices = None

    def get_system(self, name: str) -> BaseSystem:
        if name not in self._systems:
            raise KeyError(f"system '{name}' not registered")
        return self._systems[name]

    def has_system(self, name: str) -> bool:
        return name in self._systems

    def get_app(self, app_id: str) -> BaseApp:
        if app_id not in self._apps:
            raise KeyError(f"app '{app_id}' not registered")
        return self._apps[app_id]


class World:
    """Top-level container and lifecycle manager for a LifeWorld instance."""

    def __init__(
        self,
        seed: int = 42,
        epoch=None,
        mode: str = MODE_FROZEN,
        rate: float = 1.0,
        timezone_name=DEFAULT_TIMEZONE,
    ):
        self.clock = WorldClock(
            epoch=epoch, mode=mode, rate=rate, timezone_name=timezone_name
        )
        self.rng = DeterministicRNG(seed)
        self.event_contracts = build_builtin_event_registry()
        self.bus = EventBus(self.clock, self.event_contracts)
        self.async_queue = AsyncActionQueue()
        self.ctx = WorldContext(self.bus, self.clock, self.rng, self.async_queue)
        self.kernel = KernelRuntime(self.ctx)
        self.ctx.kernel = self.kernel
        self.async_queue.bind(self.ctx)
        self.business_truth = BusinessTruthRegistry()
        from lifeworld.composition.values import References

        self.references = References()
        self.seed = seed
        self.actor_runtime = None
        # How far the world has been settled. Everything before this moment has
        # already had its consequences applied.
        self._settled_to = 0
        self.handoff_sec = 0
        self.opening_receipt = None
        self.verification_baseline = {}
        self.assembly_digest = ""
        self.native_clock = None
        from lifeworld.package_runtime.renderer_failures import RendererFailures

        self.renderer_failures = RendererFailures(self)

    # ---- assembly ----

    def register_system(self, system: BaseSystem) -> BaseSystem:
        self.ctx._systems[system.name] = system
        system.register()
        for kind, resolver in getattr(
            system, "business_reference_resolvers", {}
        ).items():
            self.references.register_kind(kind, resolver)
        self.business_truth.register_system(
            system.name,
            system.business_records,
            system.business_correlations,
            query_producers=self.kernel.registry.query_producers(),
        )
        return system

    def register_app(self, app: BaseApp) -> BaseApp:
        package = getattr(app, "_package_manifest", None)
        if package is not None:
            self.business_truth.validate_presentations(
                app.app_id, package.product_contract.presentation_bindings
            )
        self.ctx._apps[app.app_id] = app
        return app

    def attach_actor_runtime(self, runtime):
        self.actor_runtime = runtime
        self.ctx.actor_runtime = runtime
        return runtime

    def publish_external_event(self, event: Event, *, new_chain: bool = True) -> Event:
        """Commit one event through the Kernel single-writer path."""
        del new_chain
        return self.kernel.publish_external_event(event)

    def get_system(self, name: str) -> BaseSystem:
        return self.ctx.get_system(name)

    @staticmethod
    def _refresh_app(app):
        from lifeworld.kernel.component_faults import ComponentUnavailable

        try:
            app.refresh_state()
        except ComponentUnavailable:
            # Retain the last committed client state. The product read path
            # reports unavailability; an unrelated App can still operate.
            pass

    def get_app(self, app_id: str) -> BaseApp:
        return self.ctx.get_app(app_id)

    @property
    def systems(self) -> dict[str, BaseSystem]:
        return dict(self.ctx._systems)

    @property
    def apps(self) -> dict[str, BaseApp]:
        return dict(self.ctx._apps)

    # ---- time ----

    def sync(self) -> list[PendingAction]:
        """Bring the world up to date through one fail-stop lifecycle boundary."""
        self.kernel.ensure_healthy()
        with self.clock.settlement_target() as now_sec:
            try:
                resolved = self._settle(now_sec)
                # Settlement may pause at an earlier event while an external Actor
                # model runs. Observe only the stable prefix; the public clock is
                # restored to now_sec before that pause leaves the lifecycle.
                # This final observation pass is a discrete moment too. Wall
                # time can advance after _settle returns, or the settled prefix
                # can precede now_sec while an Actor inference is outstanding.
                try:
                    with self.clock.pinned(self._settled_to):
                        resolved.extend(self._drain_observers(self._settled_to))
                        for app in self.ctx._apps.values():
                            self._refresh_app(app)
                finally:
                    # pinned() leaves a frozen clock at its selected moment.
                    # Restore the requested public time in both modes; the
                    # outer settlement_target carries all elapsed wall time.
                    self.clock.rebase(now_sec)
                return resolved
            except WorldFaultedError:
                raise
            except Exception as exc:
                raise self.kernel.fail_stop(
                    "world_sync_exception",
                    "world_sync",
                    exc=exc,
                    details={"requested_sec": now_sec},
                ) from exc

    def next_event_sec(self) -> int | None:
        """Return the next world moment, faulting on an impossible wakeup state."""
        self.kernel.ensure_healthy()
        now_sec = self.clock.seconds()
        try:
            return self._next_due_after(now_sec)
        except WorldFaultedError:
            raise
        except Exception as exc:
            raise self.kernel.fail_stop(
                "next_event_exception",
                "settlement_planning",
                exc=exc,
                details={"now_sec": now_sec},
            ) from exc

    def _next_due_after(self, now_sec: int) -> int | None:
        candidates: list[int] = []

        for value in (
            self.async_queue.next_event_sec(now_sec),
            self.kernel.next_due_sec(),
        ):
            if value is not None and value > now_sec:
                candidates.append(value)

        if self.ctx.has_system("simulation"):
            value = self.ctx.get_system("simulation").next_wakeup_sec(now_sec)
            if value is not None and value > now_sec:
                candidates.append(value)

        if self.actor_runtime is not None:
            value = self.actor_runtime.next_wakeup_sec(now_sec)
            if value is not None and value > now_sec:
                candidates.append(value)

        return min(candidates) if candidates else None

    def _settle(self, now_sec: int) -> list[PendingAction]:
        return self.settle_until(now_sec)

    def settle_until(
        self,
        target_sec: int,
        *,
        max_moments: int | None = None,
        revisit_current: bool = True,
    ) -> list[PendingAction]:
        """Settle through a fail-stop boundary; engine defects never resume.

        An internal work budget may stop at a fully settled moment. Callers
        using it must resume until _settled_to reaches their target. Native
        callers may set ``revisit_current=False`` after confirming that the
        current Kernel commit prefix is unchanged; ordinary callers retain the
        default current-moment observer pass.
        """
        self.kernel.ensure_healthy()
        target_sec = int(target_sec)
        if target_sec < 0:
            raise ValueError("settlement target cannot be negative")
        if max_moments is not None and (
            type(max_moments) is not int or max_moments < 1
        ):
            raise ValueError(
                "settlement slice must contain a positive number of moments"
            )
        if type(revisit_current) is not bool:
            raise TypeError("revisit_current must be a boolean")
        try:
            return self._settle_until_healthy(
                target_sec,
                max_moments=max_moments,
                revisit_current=revisit_current,
            )
        except WorldFaultedError:
            raise
        except Exception as exc:
            raise self.kernel.fail_stop(
                "settlement_exception",
                "settlement",
                exc=exc,
                details={"target_sec": target_sec, "settled_to": self._settled_to},
            ) from exc

    def _settle_until_healthy(
        self,
        target_sec: int,
        *,
        max_moments: int | None = None,
        revisit_current: bool = True,
    ) -> list[PendingAction]:
        """Advance through every due moment without flattening event time.

        The externally visible clock may already read ``target_sec`` in wall
        mode or after a wrapped sleep. Settlement temporarily rebases to the
        last stable instant, visits each timer in chronological order, drains
        its cascade, and finally returns the clock to the requested target.
        """
        target_sec = int(target_sec)
        if target_sec < self._settled_to:
            return []
        if target_sec < 0:
            raise ValueError("settlement target cannot be negative")

        resolved: list[PendingAction] = []
        current = self._settled_to
        self.clock.rebase(current)
        moments = 0
        if revisit_current:
            resolved.extend(self._settle_moment(current))
        self._settled_to = current
        if (
            self.actor_runtime is not None
            and self.actor_runtime.has_pending_inference()
        ):
            # An unfinished event owns this moment. Do not publish the caller's
            # later target until its Actor decisions and resulting effects commit.
            return resolved

        while current < target_sec:
            next_sec = self._next_due_after(current)
            if next_sec is None or next_sec > target_sec:
                break
            self.clock.skip_to(next_sec)
            resolved.extend(self._settle_moment(next_sec))
            current = next_sec
            self._settled_to = current
            moments += 1
            if (
                self.actor_runtime is not None
                and self.actor_runtime.has_pending_inference()
            ):
                return resolved
            if max_moments is not None and moments >= max_moments:
                # A complete moment (including its cascade) is observable. Do
                # not jump to the requested target while due facts remain.
                return resolved
            if moments >= 100000:
                raise self.kernel.fail_stop(
                    "settlement_safety_limit",
                    "settlement",
                    message="settlement exceeded discrete-event safety limit",
                    details={"target_sec": target_sec, "moments": moments},
                )

        self.clock.skip_to(target_sec)
        self._settled_to = target_sec
        return resolved

    def _settle_moment(self, now_sec: int) -> list[PendingAction]:
        # Pinned for the whole moment, not merely positioned at its start. In
        # wall mode the clock keeps running, so a moment whose handlers took
        # longer than one world second used to leave the clock past the instant
        # being settled -- and the next moment's check then fail-stopped the
        # world. Time spent here is carried forward on release, so a slow
        # settlement costs the agent the same world time as a fast one.
        with self.clock.pinned(now_sec):
            return self._settle_moment_pinned(now_sec)

    def _settle_moment_pinned(self, now_sec: int) -> list[PendingAction]:
        if self.clock.seconds() != now_sec:
            raise RuntimeError("world clock is not positioned at settlement moment")

        if self.ctx.has_system("simulation"):
            self.ctx.get_system("simulation").run_due(now_sec)
        self.kernel.run_due(now_sec)
        self.kernel.deliver_due(now_sec)

        resolved = self.async_queue.settle(now_sec)

        self.kernel.run_due(now_sec)
        resolved.extend(self._drain_observers(now_sec))
        return resolved

    def _drain_observers(self, now_sec: int) -> list[PendingAction]:
        resolved = []
        for _ in range(100):
            settled = self.async_queue.settle(now_sec)
            resolved.extend(settled)
            delivered = self.kernel.deliver_due(now_sec)
            plugin_decisions = 0
            if self.ctx.has_system("plugins"):
                plugin_decisions = self.ctx.get_system("plugins").poll(now_sec)
            process_decisions = 0
            if self.ctx.has_system("organization_processes"):
                process_decisions = self.ctx.get_system("organization_processes").poll(
                    now_sec
                )
            actor_decisions = 0
            if self.actor_runtime is not None:
                actor_decisions = self.actor_runtime.poll(now_sec)
            scheduled = self.kernel.run_due(now_sec)
            if not (
                delivered
                or plugin_decisions
                or process_decisions
                or actor_decisions
                or scheduled
                or settled
                or self.async_queue.has_due(now_sec)
            ):
                return resolved
        raise self.kernel.fail_stop(
            "actor_observation_cascade_limit",
            "actor_observation",
            message="observation/actor cascade exceeded safety limit",
            details={"now_sec": now_sec},
        )

    def respond_to_interrupt(
        self, ref: str, *, app_id: str, user_ref: str, token: str = ""
    ) -> PendingAction | None:
        """Satisfy an action's outstanding demand so it can continue.

        The apps expose this through their own vocabulary (``andun submit-document``,
        ``qiantong supplement`` …); this is the shared plumbing underneath.
        """
        self.kernel.ensure_healthy()
        action = self.async_queue.get(ref)
        if action is None:
            return None
        return self.async_queue.respond(
            ref, app_id=app_id, user_ref=user_ref, token=token
        )

    # ---- snapshot / restore ----

    def snapshot(self) -> dict[str, Any]:
        """Freeze the entire world into a JSON-serializable dict."""
        state = self._snapshot_without_history()
        # The EventStore already returns detached rows. Do not copy its entire
        # history a second time along with the mutable owner snapshots.
        state["kernel"]["event_store"] = self.kernel.event_store.snapshot()
        return state

    def persistence_cut(self, after_commit_seq: int) -> dict[str, Any]:
        """Trusted persistence input: current owners plus only new commits.

        This is not a restorable World snapshot until its journal prefix has
        been joined by the persistence owner. Call under the lifecycle lock.
        """
        if (
            type(after_commit_seq) is not int
            or not -1 <= after_commit_seq <= self.kernel.event_store.position
        ):
            raise ValueError("persistence cursor is outside the World journal")
        return {
            "after_commit_seq": after_commit_seq,
            "state": self._snapshot_without_history(),
            "commits": list(self.kernel.event_store.tail(after_commit_seq)),
        }

    def _snapshot_without_history(self) -> dict[str, Any]:
        return deepcopy(
            {
                "schema_id": "lifeworld.world-snapshot",
                "engine_version": ENGINE_VERSION,
                "seed": self.seed,
                "world_sec": self.clock.seconds(),
                "datetime": self.clock.iso(),
                "settled_to": self._settled_to,
                "handoff_sec": self.handoff_sec,
                "opening_receipt": self.opening_receipt,
                "verification_baseline": self.verification_baseline,
                "assembly_digest": self.assembly_digest,
                "native_clock": deepcopy(self.native_clock),
                "rng": self.rng.state(),
                "event_bus": self.bus.snapshot_counters(),
                "kernel": self.kernel.snapshot_metadata(),
                "systems": {
                    name: sys.snapshot() for name, sys in self.ctx._systems.items()
                },
                "apps": {
                    app_id: app._snapshot_runtime()
                    for app_id, app in self.ctx._apps.items()
                },
                "renderer_failures": self.renderer_failures.snapshot(),
                "async_queue": self.async_queue.snapshot(),
                "actors": self.actor_runtime.snapshot() if self.actor_runtime else None,
                "documents": self.ctx.documents.snapshot()
                if self.ctx.documents is not None
                else None,
                "personal_devices": self.ctx.personal_devices.snapshot()
                if self.ctx.personal_devices is not None
                else None,
            }
        )

    def restore(self, state: dict[str, Any]) -> None:
        """Restore the current snapshot into its identical declared assembly."""
        self.kernel.ensure_healthy()
        required = WORLD_SNAPSHOT_FIELDS
        if (
            not isinstance(state, dict)
            or set(state) != required
            or state["schema_id"] != "lifeworld.world-snapshot"
            or state["engine_version"] != ENGINE_VERSION
        ):
            raise ValueError("snapshot must use the current World format")
        if state["assembly_digest"] != self.assembly_digest:
            raise ValueError("snapshot belongs to a different Task assembly")
        if state["seed"] != self.seed:
            raise ValueError("snapshot seed differs from the declared World")
        if set(state["systems"]) != set(self.ctx._systems) or set(state["apps"]) != set(
            self.ctx._apps
        ):
            raise ValueError("snapshot requires the identical System and App assembly")
        if (state["actors"] is None) != (self.actor_runtime is None):
            raise ValueError("snapshot Actor runtime differs from the assembly")
        if (
            self.ctx.has_system("world_data")
            and state["systems"]["world_data"]["models"]
            != self.ctx.get_system("world_data").models
        ):
            raise ValueError("snapshot mechanism models differ from installed data")
        if (state["documents"] is None) != (self.ctx.documents is None):
            raise ValueError("snapshot document owner differs from the assembly")
        if (state["personal_devices"] is None) != (self.ctx.personal_devices is None):
            raise ValueError("snapshot personal-device owner differs from the assembly")
        for name in ("world_sec", "settled_to", "handoff_sec"):
            if type(state[name]) is not int or state[name] < 0:
                raise ValueError(f"invalid snapshot {name}")
        if state["settled_to"] > state["world_sec"]:
            raise ValueError("snapshot settlement is ahead of its clock")
        from .native_time import validate_native_clock

        native_clock = validate_native_clock(
            state["native_clock"], world_sec=state["world_sec"]
        )
        if (
            native_clock is not None
            and native_clock["settled_commit_seq"] > state["kernel"]["event_offset"]
        ):
            raise ValueError("native clock references a future World commit")
        try:
            if self.ctx.documents is not None:
                self.ctx.documents.restore(state["documents"])
            if self.ctx.personal_devices is not None:
                self.ctx.personal_devices.restore(state["personal_devices"])
            self.handoff_sec = state["handoff_sec"]
            self.native_clock = native_clock
            if native_clock is not None:
                self.clock.freeze()
            self.opening_receipt = deepcopy(state["opening_receipt"])
            if type(state["verification_baseline"]) is not dict:
                raise ValueError("invalid verification baseline")
            self.verification_baseline = deepcopy(state["verification_baseline"])
            world_sec = state["world_sec"]
            self.clock.rebase(world_sec)
            self._settled_to = state["settled_to"]
            self.rng.restore(state["rng"])
            self.bus.restore_counters(state["event_bus"])
            self.kernel.restore(state["kernel"])
            for name, sys_state in state["systems"].items():
                self.ctx._systems[name].restore(sys_state)
            self.async_queue.restore(state["async_queue"])
            if self.actor_runtime is not None:
                self.actor_runtime.restore(state["actors"])
            for app_id, app_state in state["apps"].items():
                self.ctx._apps[app_id]._restore_runtime(app_state)
            self.renderer_failures.restore(state["renderer_failures"])
            for app in self.ctx._apps.values():
                self._refresh_app(app)
        except Exception as error:
            # Installation may have changed several owners. This object must
            # never serve partially restored state or attempt live rollback.
            self.kernel.mark_fault(
                "snapshot_restore_failed", "owner_restore", exc=error
            )
            raise WorldFaultedError(str(self.kernel.fault["incident_id"])) from error
