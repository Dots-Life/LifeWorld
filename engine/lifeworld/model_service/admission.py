"""One process owns inference capacity across all gateway workers.

A Unix connection owns each lease, including while queued. Closing the request
or losing a worker closes that connection and releases capacity; there are no
expiring leases that can admit a replacement while the original still runs.
Only the trusted gateway can reach this mode-0600 socket.
"""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import stat
import time


_REFRESH_SEC = 30.0
_WINDOW_SEC = 60.0


@dataclass(frozen=True)
class QuotaSpec:
    quota_key: str
    tpm: int | None = None
    rpm: int | None = None


@dataclass
class _QuotaEntry:
    at: float
    tokens: int


class QuotaBucket:
    """Sliding-window 60-second TPM/RPM ledger shared across all gateway workers."""

    def __init__(self, *, window_sec: float = _WINDOW_SEC):
        self.window_sec = float(window_sec)
        self.entries: deque[_QuotaEntry] = deque()
        self.token_sum: int = 0

    def prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        while self.entries and self.entries[0].at <= cutoff:
            old = self.entries.popleft()
            self.token_sum -= old.tokens

    def can_fit(self, spec: QuotaSpec, estimated_tokens: int, now: float) -> bool:
        self.prune(now)
        if spec.rpm is not None and len(self.entries) >= spec.rpm:
            return False
        if spec.tpm is not None:
            reserve = max(0, int(estimated_tokens))
            # Starvation guard: an empty window always admits at least one request.
            if self.token_sum > 0 and self.token_sum + reserve > spec.tpm:
                return False
        return True

    def next_available_delay(self, spec: QuotaSpec, estimated_tokens: int, now: float) -> float | None:
        self.prune(now)
        if self.can_fit(spec, estimated_tokens, now):
            return 0.0
        if not self.entries:
            return None
        return max(0.01, (self.entries[0].at + self.window_sec) - now)

    def reserve(self, estimated_tokens: int, now: float) -> _QuotaEntry:
        self.prune(now)
        tokens = max(0, int(estimated_tokens))
        entry = _QuotaEntry(at=now, tokens=tokens)
        self.entries.append(entry)
        self.token_sum += tokens
        return entry

    def reconcile(self, entry: _QuotaEntry, actual_tokens: int, now: float) -> None:
        self.prune(now)
        actual = max(0, int(actual_tokens))
        if entry in self.entries:
            self.token_sum += actual - entry.tokens
            entry.tokens = actual


@dataclass(eq=False)
class Ticket:
    model: str
    priority: bool
    estimated_tokens: int = 0
    quota_entry: _QuotaEntry | None = field(default=None, repr=False)
    quota_key: str | None = field(default=None, repr=False)


class Admission:
    def __init__(
        self,
        limits: dict[str, int],
        *,
        capacity: int = 512,
        registry_state: Path | None = None,
        quotas: dict[str, QuotaSpec] | None = None,
        window_sec: float = _WINDOW_SEC,
        clock=None,
    ):
        if (
            capacity < 1
            or not limits
            or any(type(n) is not int or n < 1 for n in limits.values())
        ):
            raise ValueError("inference capacity must be positive")
        self.limits = limits
        self.capacity = capacity
        self.quotas: dict[str, QuotaSpec] = dict(quotas or {})
        self.window_sec = float(window_sec)
        self._clock = clock or time.monotonic
        self._buckets: dict[str, QuotaBucket] = {}
        self.active: Counter[str] = Counter()
        self.waiting: list[Ticket] = []
        self.changed = asyncio.Condition()
        self.registry_state = registry_state
        self._refreshed_at = float("-inf") if registry_state is None else 0.0

    def _bucket(self, quota_key: str) -> QuotaBucket:
        bucket = self._buckets.get(quota_key)
        if bucket is None:
            bucket = QuotaBucket(window_sec=self.window_sec)
            self._buckets[quota_key] = bucket
        return bucket

    def _ticket_eligible(self, ticket: Ticket, now: float) -> bool:
        if self.active[ticket.model] >= self.limits[ticket.model]:
            return False
        spec = self.quotas.get(ticket.model)
        if spec is not None:
            return self._bucket(spec.quota_key).can_fit(spec, ticket.estimated_tokens, now)
        return True

    def next_ticket(self) -> Ticket | None:
        if self.active.total() >= self.capacity:
            return None
        now = self._clock()
        eligible = [t for t in self.waiting if self._ticket_eligible(t, now)]
        return next((t for t in eligible if t.priority), next(iter(eligible), None))

    def _next_quota_wait(self, ticket: Ticket) -> float | None:
        spec = self.quotas.get(ticket.model)
        if spec is None or self.active[ticket.model] >= self.limits[ticket.model]:
            return None
        return self._bucket(spec.quota_key).next_available_delay(
            spec, ticket.estimated_tokens, self._clock()
        )

    async def acquire(self, ticket: Ticket):
        stale = (
            self.registry_state is not None
            and asyncio.get_running_loop().time() - self._refreshed_at > _REFRESH_SEC
        )
        if ticket.model not in self.limits or stale:
            if self.registry_state is None:
                raise ValueError("unknown admission model")
            from .registry import registered_snapshot

            snapshot = await asyncio.to_thread(registered_snapshot, self.registry_state)
            current = model_limits(snapshot["models"])
            current_quotas = model_quotas(snapshot["models"])
            if ticket.model not in current or set(self.limits) - set(current):
                raise ValueError("registry cannot replace existing inference capacity")
            # registered_snapshot already enforces that a definition changes
            # only through a new published version, so an edited concurrency
            # limit applies to new leases; held leases are never revoked.
            async with self.changed:
                self.limits.update(current)
                self.quotas = current_quotas
                self._refreshed_at = asyncio.get_running_loop().time()
                self.changed.notify_all()
        async with self.changed:
            self.waiting.append(ticket)
            try:
                while self.next_ticket() is not ticket:
                    delay = self._next_quota_wait(ticket)
                    if delay is not None and delay > 0:
                        try:
                            await asyncio.wait_for(self.changed.wait(), timeout=delay)
                        except TimeoutError:
                            pass
                    else:
                        await self.changed.wait()
                self.active[ticket.model] += 1
                spec = self.quotas.get(ticket.model)
                if spec is not None:
                    ticket.quota_key = spec.quota_key
                    ticket.quota_entry = self._bucket(spec.quota_key).reserve(
                        ticket.estimated_tokens, self._clock()
                    )
            finally:
                self.waiting.remove(ticket)
                self.changed.notify_all()

    async def reconcile(self, ticket: Ticket, actual_tokens: int) -> None:
        if ticket.quota_key is None or ticket.quota_entry is None:
            return
        async with self.changed:
            self._bucket(ticket.quota_key).reconcile(
                ticket.quota_entry, actual_tokens, self._clock()
            )
            self.changed.notify_all()

    async def release(self, ticket: Ticket):
        async with self.changed:
            self.active[ticket.model] -= 1
            self.changed.notify_all()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        acquisition = None
        disconnected = None
        ticket = None
        try:
            async with asyncio.timeout(5):
                data = json.loads(await reader.readline())
            if data == {"operation": "health"}:
                writer.write(b'{"status":"ready"}\n')
                await writer.drain()
                return
            keys = set(data)
            if (
                not {"model", "principal"} <= keys
                or not keys <= {"model", "principal", "estimated_tokens"}
                or not isinstance(data["model"], str)
                or not isinstance(data["principal"], str)
            ):
                raise ValueError("invalid admission request")
            est = data.get("estimated_tokens", 0)
            if type(est) is not int or est < 0:
                raise ValueError("invalid estimated_tokens")
            principal = data["principal"]
            ticket = Ticket(
                data["model"],
                principal.startswith("actor:") or principal == "judge",
                estimated_tokens=est,
            )
            acquisition = asyncio.create_task(self.acquire(ticket))
            disconnected = asyncio.create_task(reader.readline())
            done, _ = await asyncio.wait(
                (acquisition, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if acquisition not in done:
                return
            await acquisition
            writer.write(b'{"status":"admitted"}\n')
            await writer.drain()
            # Keep lease open until client closes socket; optionally accept a
            # post-call token reconciliation frame before disconnect.
            while True:
                line = await disconnected
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    break
                if (
                    isinstance(msg, dict)
                    and msg.get("operation") == "reconcile"
                    and type(msg.get("actual_tokens")) is int
                    and msg["actual_tokens"] >= 0
                ):
                    await self.reconcile(ticket, msg["actual_tokens"])
                disconnected = asyncio.create_task(reader.readline())
        except (ValueError, OSError, TimeoutError):
            pass
        finally:
            if disconnected is not None:
                disconnected.cancel()
            if acquisition is not None:
                acquisition.cancel()
                try:
                    await acquisition
                except (asyncio.CancelledError, ValueError):
                    pass
                else:
                    await self.release(ticket)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def model_limits(models: list[dict]) -> dict[str, int]:
    limits = {}
    for row in models:
        limit = row["litellm_params"].get("max_parallel_requests")
        if type(limit) is not int or limit < 1:
            raise ValueError(
                f"{row['model_name']} requires explicit max_parallel_requests"
            )
        limits[row["model_name"]] = limit
    return limits


def model_quotas(models: list[dict]) -> dict[str, QuotaSpec]:
    """Extract optional shared Admission-owned sliding-window TPM/RPM quotas."""
    quotas: dict[str, QuotaSpec] = {}
    for row in models:
        raw = (row.get("model_info") or {}).get("admission_quotas")
        if not raw:
            continue
        if not isinstance(raw, dict):
            raise ValueError(f"{row['model_name']} invalid admission_quotas")
        tpm = raw.get("tpm")
        rpm = raw.get("rpm")
        if tpm is not None and (type(tpm) is not int or tpm < 1):
            raise ValueError(f"{row['model_name']} admission_quotas.tpm must be positive int")
        if rpm is not None and (type(rpm) is not int or rpm < 1):
            raise ValueError(f"{row['model_name']} admission_quotas.rpm must be positive int")
        if tpm is None and rpm is None:
            continue
        quota_key = raw.get("quota_key") or row["model_name"]
        if not isinstance(quota_key, str) or not quota_key.strip():
            raise ValueError(f"{row['model_name']} admission_quotas.quota_key must be non-empty str")
        quotas[row["model_name"]] = QuotaSpec(quota_key=quota_key.strip(), tpm=tpm, rpm=rpm)
    return quotas


async def main():
    from .supervisor import bind_parent_lifetime

    bind_parent_lifetime()
    root = Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"])
    models = json.loads((root / "models.json").read_text())
    admission = Admission(
        model_limits(models),
        registry_state=root,
        quotas=model_quotas(models),
    )
    path = root / "admission.sock"
    # SIGKILL cannot unlink the socket. The lifetime lock is released by the
    # kernel even then, so a replacement can reclaim stale state without
    # stealing a live admission owner's endpoint or its capacity accounting.
    with (root / "admission.lock").open("a") as owner:
        os.fchmod(owner.fileno(), 0o600)
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            existing = path.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISSOCK(existing.st_mode):
                raise RuntimeError("admission endpoint is not a socket")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError("admission endpoint still has a live owner")
        server = await asyncio.start_unix_server(
            admission.serve, path=path, limit=16384
        )
        path.chmod(0o600)
        owned = path.stat()
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stopping.set)
        try:
            async with server:
                await stopping.wait()
        finally:
            try:
                current = path.lstat()
            except FileNotFoundError:
                pass
            else:
                if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                    path.unlink()


if __name__ == "__main__":
    asyncio.run(main())
