"""Bound authenticated traffic independently of idle sockets and other scopes."""

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
import logging


class AdmissionError(Exception):
    def __init__(self, status, reason="invalid_request", *, diagnosed=False):
        self.status = status
        self.reason = reason
        self.diagnosed = diagnosed


@dataclass(frozen=True)
class Limits:
    active: int
    per_run: int
    connections: int
    per_run_connections: int


@dataclass(frozen=True)
class ConnectionLimits:
    global_connections: int
    per_run: int


@dataclass(frozen=True, eq=False)
class ConnectionLease:
    route: tuple[str, str]
    kind: str
    started: float


# Sized for a 360-Trial platform provisioning ~96 sandboxes at once: every
# running Trial holds a clock channel, and every provisioning sandbox pulls the
# ~1.75 GB native bundle (16 artifacts starved a 48-wide wave into 502s).
DEFAULT_LIMITS = {
    "time": Limits(512, 1, 1024, 4),
    "models": Limits(512, 4, 1536, 12),
    # Ordinary product requests retain their full connection allowance even
    # when every computer keeps its change subscriptions open.
    "products": Limits(1024, 16, 360 * 48, 48),
    "artifacts": Limits(128, 1, 512, 2),
}
# A queued bundle download waits for a slot rather than failing the sandbox.
SCOPE_WAIT_SECONDS = {"artifacts": 600}
PRODUCT_SUBSCRIPTIONS = ConnectionLimits(360 * 48, 48)
DIAGNOSTIC_INTERVAL = 5
DIAGNOSTIC_ENTRIES = 1024
DIAGNOSTIC_REASONS = (
    "scope_connections_exhausted", "run_capacity_timeout", "scope_capacity_timeout", "admitted_after_wait"
)


class Admission:
    def __init__(self, *, limits=None, wait_seconds=60, product_subscriptions=PRODUCT_SUBSCRIPTIONS):
        self.limits = limits or DEFAULT_LIMITS
        self.wait_seconds = wait_seconds
        self.slots = {
            scope: asyncio.Semaphore(v.active) for scope, v in self.limits.items()
        }
        self.runs = {}
        self.connections = {scope: 0 for scope in self.limits}
        self.connection_limits = {
            (scope, "request"): ConnectionLimits(v.connections, v.per_run_connections)
            for scope, v in self.limits.items()
        }
        if "products" in self.limits:
            self.connection_limits["products", "subscription"] = product_subscriptions
        if any(v.global_connections < 1 or v.per_run < 1 for v in self.connection_limits.values()):
            raise ValueError("connection budgets must be positive")
        self.class_connections = dict.fromkeys(self.connection_limits, 0)
        self._diagnostics = OrderedDict()

    def attach(self, route, kind):
        run, scope = route
        # Unknown scopes/classes never obtain another class's allowance.
        limit = self.connection_limits[scope, kind]
        entry = self.runs.get(route)
        leases = entry["leases"][kind] if entry else ()
        if self.class_connections[scope, kind] >= limit.global_connections or (
            len(leases) >= limit.per_run
        ):
            self._log(
                route, kind, asyncio.get_running_loop().time(), "scope_connections_exhausted"
            )
            raise AdmissionError(503, "scope_connections_exhausted", diagnosed=True)
        if entry is None:
            entry = self.runs[route] = {
                "leases": {k: set() for s, k in self.connection_limits if s == scope},
                "slots": asyncio.Semaphore(self.limits[scope].per_run),
            }
        lease = ConnectionLease(route, kind, asyncio.get_running_loop().time())
        entry["leases"][kind].add(lease)
        self.class_connections[scope, kind] += 1
        self.connections[scope] += 1
        return lease

    def detach(self, lease):
        route, kind = lease.route, lease.kind
        entry = self.runs[route]
        # A wrong owner or double release fails before counters can underflow.
        entry["leases"][kind].remove(lease)
        self.class_connections[route[1], kind] -= 1
        self.connections[route[1]] -= 1
        if not any(entry["leases"].values()):
            for connection_kind in entry["leases"]:
                for reason in DIAGNOSTIC_REASONS:
                    key = (route, connection_kind, reason)
                    diagnostic = self._diagnostics.pop(key, None)
                    if diagnostic and diagnostic["count"]:
                        self._emit(*key, diagnostic)
            del self.runs[route]

    @asynccontextmanager
    async def request(self, lease):
        route, kind = lease.route, lease.kind
        if lease not in self.runs[route]["leases"][kind]:
            raise ValueError("request has no owned connection lease")
        run, scope = route
        started = asyncio.get_running_loop().time()
        deadline = started + max(self.wait_seconds, SCOPE_WAIT_SECONDS.get(scope, 0))
        try:
            # Wait for this run first: one busy run cannot occupy the global
            # pool while all its requests wait for its own per-run capacity.
            async with asyncio.timeout_at(deadline):
                await self.runs[route]["slots"].acquire()
        except TimeoutError:
            self._log(route, kind, started, "run_capacity_timeout")
            raise AdmissionError(503, "run_capacity_timeout", diagnosed=True) from None
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    await self.slots[scope].acquire()
            except TimeoutError:
                self._log(route, kind, started, "scope_capacity_timeout")
                raise AdmissionError(503, "scope_capacity_timeout", diagnosed=True) from None
            try:
                if asyncio.get_running_loop().time() - started >= 0.1:
                    self._log(route, kind, started, "admitted_after_wait")
                yield
            finally:
                self.slots[scope].release()
        finally:
            self.runs[route]["slots"].release()

    def _log(self, route, kind, started, reason):
        now = asyncio.get_running_loop().time()
        key = (route, kind, reason)
        if key not in self._diagnostics:
            if len(self._diagnostics) >= DIAGNOSTIC_ENTRIES:
                old_key, old = self._diagnostics.popitem(last=False)
                if old["count"]:
                    self._emit(*old_key, old)
            self._diagnostics[key] = {"count": 0, "next_at": 0, "max_wait": 0}
        value = self._diagnostics[key]
        value["count"] += 1
        value["max_wait"] = max(value["max_wait"], now - started)
        if now >= value["next_at"]:
            self._emit(route, kind, reason, value)
            value.update(count=0, next_at=now + DIAGNOSTIC_INTERVAL, max_wait=0)

    def _emit(self, route, kind, reason, value):
        entry = self.runs.get(route)
        leases = entry["leases"][kind] if entry else ()
        oldest = max((asyncio.get_running_loop().time() - p.started for p in leases), default=0)
        logging.getLogger(__name__).warning(
            "runtime admission: run=%s scope=%s reason=%s connection_class=%s "
            "events=%s wait_seconds=%.3f run_connections=%s class_connections=%s "
            "connections=%s oldest_connection_seconds=%.3f",
            *route,
            reason,
            kind,
            value["count"],
            value["max_wait"],
            len(leases),
            self.class_connections[route[1], kind],
            self.connections[route[1]],
            oldest,
        )
