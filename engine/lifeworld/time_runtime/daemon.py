"""Run-scoped trusted HTTP bridge to one native guest, never to host exec.

The provider injects an async factory that prepares artifacts, binds the World,
configures network ACLs and starts NativeGuest. Both listeners belong to the
controller network and must be denied by the guest's enforced egress policy.
Only this module's CUA result body may flow to ordinary computer tools.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import cast

from .computer import (
    MAX_READ,
    POINTER_COMMANDS,
    ComputerService,
    integer,
    object_fields,
)
from .process import Chunk, EpisodeEndedError, ExitReceipt, ProcessChannel

DESKTOP_PROGRESS_POLL_SEC = 5
CUA_HEARTBEAT_SEC = 10

MAX_BODY = 24 * 1024 * 1024
OUTPUT_BATCH_CHUNKS = 128
OUTPUT_BATCH_BYTES = 1024 * 1024
OUTPUT_BATCH_LEASES = 64
MUTATION_POLL_SECONDS = 20
MAX_HTTP_CONNECTIONS = 64
IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
EVIDENCE_NAMES = {"stdout.jsonl", "stdout.timing.jsonl", "stderr.txt"}


def identity(value):
    if type(value) is not str or not IDENTITY.fullmatch(value):
        raise ValueError("invalid request identity")
    return value


def encode_receipt(value):
    return asdict(value)


def encode_output(value):
    if isinstance(value, ExitReceipt) or getattr(value, "kind", None) == "exit":
        return encode_receipt(value)
    return {
        "kind": "chunk",
        "data_b64": base64.b64encode(value.data).decode(),
        "receipt": value.receipt,
        "world_time_ns": value.world_time_ns,
        "eof": value.eof,
        "returncode": value.returncode,
    }


@dataclass
class RemoteProcess:
    channel: ProcessChannel
    log_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    output_return_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: asyncio.Task[Chunk | ExitReceipt] | None = None
    cached: Chunk | ExitReceipt | None = None
    sequence: int = 0
    inputs: dict = field(default_factory=dict)
    closed: bool = False
    workspace_epoch: int = 0
    retiring: bool = False
    output_mode: str | None = None
    batches: dict = field(default_factory=dict)
    returned_batches: set = field(default_factory=set)

    def select_output_mode(self, mode):
        if self.output_mode not in (None, mode):
            raise ValueError(
                "native process output already has a different consumer mode"
            )
        self.output_mode = mode

    async def receive(self, sequence, wait_seconds):
        async with self.lock:
            self.select_output_mode("frames")
            if self.retiring:
                raise RuntimeError("workspace is retiring this process output")
            if sequence != self.sequence:
                raise ValueError(
                    "native output cursor does not match its retained frame"
                )
            if self.closed:
                raise RuntimeError("native process was retired")
            if self.cached is None:
                if self.pending is None:
                    self.pending = asyncio.create_task(self.channel.receive())
                try:
                    self.cached = await asyncio.wait_for(
                        asyncio.shield(self.pending), wait_seconds
                    )
                except TimeoutError:
                    return {"pending": True, "sequence": self.sequence}
                self.pending = None
            return {
                "pending": False,
                "sequence": self.sequence,
                "output": encode_output(self.cached),
            }

    async def acknowledge(self, sequence, receipt):
        async with self.lock:
            self.select_output_mode("frames")
            if self.retiring:
                raise RuntimeError("workspace is retiring this process output")
            if (
                self.cached is None
                or sequence != self.sequence
                or getattr(self.cached, "kind", None) == "exit"
                or self.cached.receipt != receipt
            ):
                raise ValueError("ACK does not own this process output frame")
            await self.channel.acknowledge(receipt)
            self.cached = None
            self.sequence += 1
            return {"acknowledged": True}

    async def claim_output(self, sequence, lease_id, wait_seconds):
        """Transfer bounded queued output from device owners to one host lease.

        The mutation journal owns this transaction through response loss. Raw
        frames stay replayable until release; source cuts are never combined.
        """
        async with self.lock:
            self.select_output_mode("batches")
            if self.retiring:
                raise RuntimeError("workspace is retiring this process output")
            if lease_id in self.returned_batches:
                raise ValueError("native output batch was already returned")
            if lease_id in self.batches:
                batch = self.batches[lease_id]
                if (
                    batch["state"] != "ready"
                    or batch["response"]["sequence"] != sequence
                ):
                    raise ValueError("native output batch claim changed or failed")
                return batch["response"]
            if self.closed or sequence != self.sequence:
                raise ValueError("native output batch does not own the current cursor")
            if len(self.batches) >= OUTPUT_BATCH_LEASES:
                raise RuntimeError(
                    "native output consumer exceeded its retained batch budget"
                )
            if self.cached is None:
                if self.pending is None:
                    self.pending = asyncio.create_task(self.channel.receive())
                try:
                    self.cached = await asyncio.wait_for(
                        asyncio.shield(self.pending), wait_seconds
                    )
                except TimeoutError:
                    return {"pending": True, "sequence": self.sequence}
                self.pending = None
            response = {
                "pending": False,
                "sequence": sequence,
                "next_sequence": sequence,
                "lease_id": None,
                "admission": None,
                "outputs": [],
            }
            if getattr(self.cached, "kind", None) != "exit":
                # This transfers existing bytes, with their original native
                # cuts, to the controller. It neither reads nor mutates World
                # state. Keep the RUN owner until consumption, but leave fresh
                # World admission to actual business input/tool boundaries.
                # This applies to all bytes; transport never interprets a
                # harness heartbeat or guesses whether text is meaningful.
                admission = await self.channel.clock.transition(
                    "begin", "output-batch:" + lease_id, fresh_world=False
                )
                response.update(lease_id=lease_id, admission=encode_receipt(admission))
                self.batches[lease_id] = {"state": "building", "response": response}
            size = 0
            while self.cached is not None:
                output = self.cached
                is_exit = getattr(output, "kind", None) == "exit"
                length = 0 if is_exit else len(cast(Chunk, output).data)
                if length > OUTPUT_BATCH_BYTES:
                    raise RuntimeError(
                        "native output frame exceeds the batch byte budget"
                    )
                if response["outputs"] and size + length > OUTPUT_BATCH_BYTES:
                    break
                # Admission precedes every original ACK, in the original order.
                # A failed ACK keeps the unfinished batch visibly owned.
                if not is_exit:
                    await self.channel.acknowledge(output.receipt)
                response["outputs"].append(encode_output(output))
                size += length
                self.cached = None
                self.sequence += 1
                if (
                    is_exit
                    or cast(Chunk, output).eof
                    or len(response["outputs"]) >= OUTPUT_BATCH_CHUNKS
                    or size >= OUTPUT_BATCH_BYTES
                    or self.channel.outputs.empty()
                ):
                    break
                self.cached = await self.channel.receive()
            response["next_sequence"] = self.sequence
            if response["lease_id"] is not None:
                self.batches[lease_id]["state"] = "ready"
            return response

    async def release_output(self, lease_id):
        # A claim can wait for the next guest output while holding the stream
        # cursor lock. Returning an already-published batch must remain possible
        # during that wait: its consumer has finished, and retaining its RUN
        # owner would prevent the guest from reaching the very next output.
        # Returns have their own serialization; only a ready batch is returnable,
        # so the claim's begin -> ACK -> publish transaction stays indivisible.
        async with self.output_return_lock:
            self.select_output_mode("batches")
            result = {"released": True, "lease_id": lease_id}
            if lease_id in self.returned_batches:
                return result
            batch = self.batches.get(lease_id)
            if batch is None or batch["state"] != "ready":
                raise ValueError("native output batch has no complete consumer lease")
            await self.channel.clock.transition("finish", "output-batch:" + lease_id)
            # The mutation journal keeps this same dictionary. Retire its raw
            # bytes atomically into a small tombstone, so a released claim can
            # never re-execute or replay already-consumed output.
            batch["response"].clear()
            batch["response"].update(result)
            del self.batches[lease_id]
            self.returned_batches.add(lease_id)
            return result

    async def close(self, *, force=False):
        # ProcessChannel.close returns every remaining device receipt. It must
        # not steal one halfway through claim's begin -> ACK -> publish transfer.
        async with self.lock:
            if self.retiring:
                raise RuntimeError("workspace owns retirement of this process")
            result = await self.channel.close(force=force)
            self.closed = True
            return result


class NativeGuestService:
    """One run's process registry, idempotent mutations and evidence namespace."""

    def __init__(
        self,
        factory,
        *,
        run_id: str,
        evidence_root: Path,
        lifecycle="evaluation",
        diagnostic_root: Path | None = None,
    ):
        if lifecycle not in {"evaluation", "workspace"}:
            raise ValueError("unsupported native computer lifecycle")
        self.lifecycle = lifecycle
        self.factory, self.run_id = factory, identity(run_id)
        self.evidence_root = Path(evidence_root)
        from .diagnostic_logs import RuntimeLogSource

        self.diagnostic_logs = (
            RuntimeLogSource(diagnostic_root) if diagnostic_root is not None else None
        )
        self.guest = None
        self.state = "prepared"
        self.processes = {}
        self.logs = {}
        self.operations = {}
        self.requests = {}
        self.failure = None
        self.start_lock = asyncio.Lock()
        self.command_tasks = set()
        self.closing_requested = False
        self.snapshot = None
        self.snapshot_lock = asyncio.Lock()
        self.capture_lock = asyncio.Lock()
        self.capture_process = None
        self.screenshot_task = None
        self.desktop_failure = None
        self.capture_failures = 0
        self.workspace = None
        if lifecycle == "workspace":
            from .workspace import NativeWorkspace

            self.workspace = NativeWorkspace(self)

    async def capture_timeout(self, message):
        self.capture_failures += 1
        import logging

        from .diagnostics import host_health

        try:
            guest = self.ready()
            logging.getLogger(__name__).warning(
                "Desktop observation timed out: count=%s health=%s clock=%s",
                self.capture_failures,
                json.dumps(
                    await asyncio.to_thread(
                        host_health, (child.pid for child in guest.children)
                    )
                ),
                json.dumps(guest.calendar.diagnostics()),
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "Desktop timeout diagnostics unavailable"
            )
        fatal = self.capture_failures >= 3
        if fatal:
            self.desktop_failure = {"command": "screenshot", "message": message}
        return {
            "success": False,
            "code": "desktop_timeout",
            "error": message,
            "retryable": not fatal,
            "fatal": fatal,
        }

    async def start(self):
        async with self.start_lock:
            if self.state != "prepared" or self.closing_requested:
                raise RuntimeError("native run cannot start twice")
            self.state = "starting"
            try:
                self.evidence_root.mkdir(mode=0o700, parents=True, exist_ok=False)
                self.guest = await self.factory()
                if self.closing_requested:
                    await self.guest.close()
                    raise RuntimeError("native run was closed during startup")
                if self.guest.clock is None or self.guest.processes is None:
                    raise RuntimeError("native factory returned an unstarted guest")
                if self.workspace is not None:
                    self.guest.processes.lifecycle = "workspace"
                    self.guest.processes.on_workspace_exit = (
                        self.workspace.execution_ended
                    )
                self.state = "ready"
            except BaseException as error:
                self.state = "failed"
                self.failure = f"{type(error).__name__}: {error}"
                if self.guest is not None:
                    try:
                        await self.guest.close()
                    except Exception as close_error:
                        error.add_note(
                            f"Startup cleanup failed: {type(close_error).__name__}"
                        )
                raise
            return self.status()

    def status(self, *, include_output_ownership=False):
        guest = self.guest
        result = {
            "run_id": self.run_id,
            "state": self.state,
            "desktop_failure": self.desktop_failure,
            "capabilities": ["native_output_batches"]
            + (["native_diagnostic_logs"] if self.diagnostic_logs is not None else []),
        }
        if guest is not None:
            if guest.failure.done() and not guest.closing:
                self.state = result["state"] = "failed"
                self.failure = self.failure or str(guest.failure.result())
            if guest.clock is not None:
                result.update(
                    epoch_ns=guest.clock.epoch_ns,
                    world_resolution_ns=guest.clock.world_resolution_ns,
                    now_ns=guest.calendar.now_ns,
                    handoff=guest.handoff,
                    clock=guest.calendar.diagnostics(),
                    termination=guest.calendar.termination,
                )
                if include_output_ownership:
                    result["process_output_ownership"] = (
                        guest.process_output_ownership()
                    )
        if self.failure is not None:
            result["failure"] = self.failure
        if self.workspace is not None:
            result["workspace"] = self.workspace.status()
            if self.workspace.handoff is not None:
                result["handoff"] = dict(self.workspace.handoff)
        return result

    def ready(self):
        if self.status()["state"] != "ready":
            if self.failure is not None:
                raise RuntimeError("native guest failed: " + self.failure)
            raise RuntimeError("native guest is not ready")
        return self.guest

    async def abort(self, message):
        if type(message) is not str or not message or len(message) > 4096:
            raise ValueError("invalid native failure description")
        self.failure = message
        self.state = "failed"
        if self.guest is not None:
            self.guest.calendar.fail(RuntimeError(message))
        return {"aborted": True}

    async def close(self):
        self.closing_requested = True
        async with self.start_lock:
            if self.state == "closed":
                return {"closed": True}
            self.state = "closing"
            if self.workspace is not None and self.workspace.lease_watch is not None:
                self.workspace.lease_watch.cancel()
                await asyncio.gather(self.workspace.lease_watch, return_exceptions=True)
            async with self.snapshot_lock:
                if self.snapshot is not None:
                    await asyncio.to_thread(self.snapshot.close)
            if self.guest is not None:
                await self.guest.close()
            pending = []
            for process in self.processes.values():
                if process.pending is not None:
                    process.pending.cancel()
                    pending.append(process.pending)
            for task in self.command_tasks:
                task.cancel()
                pending.append(task)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self.state = "closed"
            return {"closed": True}

    async def mutate(self, path, request):
        object_fields(request, ("request_id", "params"))
        key = identity(request["request_id"])
        if type(request["params"]) is not dict:
            raise ValueError("native operation parameters must be an object")
        signature = hashlib.sha256(
            json.dumps(
                [path, request["params"]],
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).digest()
        if key in self.requests:
            previous, task = self.requests[key]
            if signature != previous:
                raise ValueError("request identity was reused for another operation")
        else:
            if len(self.requests) >= 200_000:
                raise RuntimeError("native request replay journal is full")
            task = asyncio.create_task(
                self.dispatch(path, request["params"]), name="native:" + path
            )
            self.requests[key] = (signature, task)
            # A dropped HTTP connection cannot cancel an admitted mutation.
            task.add_done_callback(
                lambda done: done.exception() if not done.cancelled() else None
            )
        return await asyncio.shield(task)

    def process(self, key):
        key = identity(key)
        if key not in self.processes:
            raise ValueError("process does not belong to this run")
        process = self.processes[key]
        if (
            self.workspace is not None
            and process.workspace_epoch != self.workspace.epoch
        ):
            raise ValueError("process belongs to a retired workspace execution")
        return process

    async def dispatch(self, path, params):
        if path.startswith("/workspace/"):
            if self.workspace is None:
                raise ValueError("evaluation guests cannot become personal workspaces")
            return await self.workspace.dispatch(path, params)
        if path == "/start":
            object_fields(params, ())
            return await self.start()
        if path == "/close":
            object_fields(params, ())
            return await self.close()
        if path == "/abort":
            object_fields(params, ("message",))
            return await self.abort(params["message"])
        if path == "/evidence/read":
            return await self.read_evidence(params)
        if path == "/inspection/start":
            if self.workspace is not None:
                raise ValueError(
                    "workspace executions require their own sealed handoff"
                )
            object_fields(params, ())
            guest = self.ready()
            async with self.snapshot_lock:
                if self.snapshot is None:
                    from .snapshot import FrozenFilesystem

                    snapshot = FrozenFilesystem(guest)
                    await asyncio.to_thread(snapshot.prepare)
                    self.snapshot = snapshot
                result = await guest.processes.begin_inspection()
                self.capture_process = None
                return result
        if path in {
            "/snapshot/read",
            "/snapshot/archive",
            "/snapshot/stat",
            "/snapshot/discover",
        }:
            if self.workspace is not None:
                raise ValueError("workspace turns do not produce verifier snapshots")
            object_fields(
                params,
                ("path", "maximum_bytes")
                if path.endswith("/read")
                else ("path", "policy")
                if path.endswith("/discover")
                else ("path",),
            )
            guest = self.ready()
            async with self.snapshot_lock:
                self.ready()
                if self.snapshot is None:
                    from .snapshot import FrozenFilesystem

                    snapshot = FrozenFilesystem(guest)
                    await asyncio.to_thread(snapshot.prepare)
                    self.snapshot = snapshot
                if path.endswith("/discover"):
                    return {
                        "listing": await asyncio.to_thread(
                            self.snapshot.discover, params["path"], params["policy"]
                        ),
                        "cut": guest.processes.snapshot,
                    }
                if path.endswith("/stat"):
                    return {
                        "entry": await asyncio.to_thread(
                            self.snapshot.stat, params["path"]
                        ),
                        "cut": guest.processes.snapshot,
                    }
                if path.endswith("/archive"):
                    return {
                        "archive": await asyncio.to_thread(
                            self.snapshot.archive, params["path"]
                        ),
                        "cut": guest.processes.snapshot,
                    }
                return {
                    "file": await asyncio.to_thread(
                        self.snapshot.read, params["path"], params["maximum_bytes"]
                    ),
                    "cut": guest.processes.snapshot,
                }
        guest = self.ready()
        if path == "/agent/census":
            object_fields(params, ())
            return await guest.processes.agent_census()
        if path == "/agent/exit-wait":
            object_fields(params, ("pids",))
            return await guest.processes.agent_exit_wait(params["pids"])
        if path == "/bootstrap/configure":
            # Trust comes only from this run's fixed product gateway, never an
            # arbitrary certificate or private key supplied by the controller.
            gateways = guest.gateways
            if gateways.product_ca is not None:
                if set(params.get("domains", ())) != set(gateways.product_domains):
                    raise ValueError("guest products differ from TLS identities")
                params = {**params, "trusted_ca": gateways.product_ca}
            # v3.6 F-11: distinct public product addresses only when this
            # run's network namespace actually routes them to the gateway.
            network = guest.network
            if network is not None and network.public_product_addresses:
                params = {**params, "public_addresses": True}
            value, _ = await guest.processes.request(
                "configure", {**params, "lifecycle": self.lifecycle}
            )
            return value
        if path == "/process/open":
            self.ready().calendar.require_business_open()
            object_fields(
                params,
                ("argv", "env", "cwd", "episode_primary"),
                ("process_user", "log_id", "unrestricted_work"),
            )
            if (
                not isinstance(params["argv"], list)
                or not params["argv"]
                or any(
                    type(item) is not str or "\x00" in item for item in params["argv"]
                )
            ):
                raise ValueError("invalid guest argv")
            if type(params["env"]) is not dict or any(
                type(k) is not str
                or type(v) is not str
                or not k
                or "=" in k
                or "\x00" in k + v
                for k, v in params["env"].items()
            ):
                raise ValueError("invalid guest environment")
            if (
                type(params["cwd"]) is not str
                or not params["cwd"].startswith("/")
                or "\x00" in params["cwd"]
            ):
                raise ValueError("guest cwd must be an absolute path")
            if (
                params.get("process_user") not in (None, "user", "1000")
                or type(params["episode_primary"]) is not bool
            ):
                raise ValueError(
                    "native process requires UID 1000 and explicit primary ownership"
                )
            unrestricted_work = params.get("unrestricted_work", False)
            if type(unrestricted_work) is not bool:
                raise ValueError("unrestricted_work must be an explicit boolean")
            if (
                self.workspace is not None
                and params["episode_primary"]
                and self.workspace.active_run is None
            ):
                raise ValueError(
                    "workspace requires an attached execution before spawning its Agent"
                )
            log_id = identity(params.get("log_id") or uuid.uuid4().hex)
            if log_id in self.logs:
                raise ValueError("native evidence namespace is already registered")
            self.logs[log_id] = self.evidence_root / log_id
            channel = await guest.open_native_process(
                params["argv"],
                params["env"],
                params["cwd"],
                process_user="user",
                log_dir=self.logs[log_id],
                episode_primary=params["episode_primary"],
                unrestricted_work=unrestricted_work,
            )
            key = uuid.uuid4().hex
            self.processes[key] = RemoteProcess(
                channel,
                log_id,
                workspace_epoch=self.workspace.epoch if self.workspace else 0,
            )
            return {
                "process_id": key,
                "pid": channel.pid,
                "log_id": log_id,
                "epoch_ns": guest.clock.epoch_ns,
                "world_resolution_ns": guest.clock.world_resolution_ns,
            }
        if path in ("/clock/begin", "/clock/finish"):
            object_fields(
                params, ("identity",), ("atomic",) if path.endswith("begin") else ()
            )
            key = params["identity"]
            if type(key) is not str or not key or key.strip() != key or len(key) > 248:
                raise ValueError("invalid clock operation identity")
            if path.endswith("begin"):
                atomic = params.get("atomic", False)
                if type(atomic) is not bool or key in self.operations:
                    raise ValueError("native clock operation identity already exists")
                self.operations[key] = "opening"
                receipt = await guest.clock.transition(
                    "begin_io" if atomic else "begin", "remote:" + key
                )
                self.operations[key] = "active"
            else:
                if self.operations.get(key) != "active":
                    raise ValueError("native clock operation has no active owner")
                receipt = await guest.clock.transition("finish", "remote:" + key)
                self.operations[key] = "finished"
            return encode_receipt(receipt)
        if path == "/bootstrap/complete":
            object_fields(params, ("process_id", "receipt"))
            process = self.process(params["process_id"])
            if (
                not process.channel.episode_primary
                or params["receipt"] not in process.inputs
            ):
                raise ValueError(
                    "bootstrap handoff requires a primary process's actual input receipt"
                )
            if self.workspace is None:
                await guest.complete_bootstrap(process.inputs[params["receipt"]])
            else:
                await self.workspace.complete_bootstrap(
                    process.inputs[params["receipt"]]
                )
            return {"completed": True}
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "process":
            raise ValueError("unknown native service operation")
        process = self.process(parts[1])
        method = parts[2]
        if method == "claim-output":
            object_fields(params, ("sequence", "lease_id", "wait_seconds"))
            seconds = params["wait_seconds"]
            if type(seconds) not in (int, float) or not 0 < seconds <= 20:
                raise ValueError("invalid host polling budget")
            return await process.claim_output(
                integer(params["sequence"]), identity(params["lease_id"]), seconds
            )
        if method == "release-output":
            object_fields(params, ("lease_id",))
            return await process.release_output(identity(params["lease_id"]))
        if method == "send":
            object_fields(params, ("data_b64",))
            data = base64.b64decode(params["data_b64"], validate=True)
            receipt = await process.channel.send(data)
            process.inputs[receipt.receipt] = receipt
            return encode_receipt(receipt)
        if method == "end-input":
            object_fields(params, ())
            return encode_receipt(await process.channel.end_input())
        if method == "ack":
            object_fields(params, ("sequence", "receipt"))
            return await process.acknowledge(
                integer(params["sequence"]), integer(params["receipt"])
            )
        if method == "close":
            object_fields(params, (), ("force",))
            force = params.get("force", False)
            if type(force) is not bool:
                raise ValueError("native force-close requires an explicit boolean")
            result = await process.close(force=force)
            return encode_receipt(result)
        raise ValueError("unknown native process operation")

    async def read_evidence(self, params):
        object_fields(params, ("log_id", "name", "offset", "length"))
        key, name = identity(params["log_id"]), params["name"]
        if key not in self.logs or name not in EVIDENCE_NAMES:
            raise ValueError("evidence is not a registered process stream")
        offset = integer(params["offset"])
        length = integer(params["length"], maximum=MAX_READ)

        def read():
            # No process receive, ACK, clock owner or arbitrary host pathname.
            path = self.logs[key] / name
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read(length)
            return {"content_b64": base64.b64encode(data).decode(), "length": len(data)}

        return await asyncio.to_thread(read)

    async def read_diagnostics(self, params):
        # Host observation is valid during startup, failure and after guest
        # close. It must not acquire a calendar operation or require ready().
        if self.diagnostic_logs is None:
            raise ValueError("native host diagnostic source is not configured")
        return await asyncio.to_thread(self.diagnostic_logs.read, params)

    async def poll(self, path, params):
        self.ready()
        object_fields(params, ("wait_seconds",), ("sequence",))
        seconds = params["wait_seconds"]
        if type(seconds) not in (int, float) or not 0 < seconds <= 20:
            raise ValueError("invalid host polling budget")
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "process":
            raise ValueError("unknown native poll endpoint")
        process = self.process(parts[1])
        if parts[2] == "receive":
            return await process.receive(integer(params.get("sequence")), seconds)
        if parts[2] == "wait-exit":
            try:
                receipt = await asyncio.wait_for(process.channel.wait_exit(), seconds)
            except TimeoutError:
                return {"pending": True}
            return {"pending": False, "output": encode_receipt(receipt)}
        raise ValueError("unknown native poll operation")

    async def run_guest(self, argv, *, timeout=300):
        guest = self.ready()
        log_id = uuid.uuid4().hex
        logs = self.evidence_root / log_id
        process = await guest.open_native_process(
            argv,
            {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "HOME": "/home/user",
                "DISPLAY": ":0",
            },
            "/home/user",
            process_user="user",
            log_dir=logs,
            episode_primary=False,
            # This surface belongs to the trusted controller. It is used for
            # setup-only desktop commands and pointer helpers; the evaluated
            # harness has its own primary process in the restricted work group.
            unrestricted_work=True,
        )
        output = bytearray()
        source = None
        try:
            async with asyncio.timeout(timeout):
                while True:
                    chunk = await process.receive()
                    if getattr(chunk, "kind", None) == "exit":
                        result = chunk
                        break
                    async with guest.clock.operation("cua-output:" + uuid.uuid4().hex):
                        if len(output) + len(chunk.data) > MAX_BODY:
                            raise ValueError(
                                "guest command output exceeded its bounded buffer"
                            )
                        output.extend(chunk.data)
                        if chunk.data:
                            source = {
                                "world_time_ns": chunk.world_time_ns,
                                "receipt": chunk.receipt,
                            }
                        await process.acknowledge(chunk.receipt)
                    if chunk.eof:
                        result = await process.wait_exit()
                        break

            def read_stderr():
                with (logs / "stderr.txt").open("rb") as stream:
                    data = stream.read(MAX_BODY + 1)
                if len(data) > MAX_BODY:
                    raise ValueError("guest stderr exceeded its bounded buffer")
                return data.decode(errors="replace")

            stderr = await asyncio.to_thread(read_stderr)
            return {
                "success": True,
                "stdout": output.decode(errors="replace"),
                "stderr": stderr,
                "return_code": result.returncode,
                "source": source
                or {"world_time_ns": result.world_time_ns, "receipt": result.receipt},
            }
        finally:
            await process.close()

    async def cua(self, body):
        try:
            if body.get("command") != "screenshot":
                self.ready().calendar.require_business_open()
            if body.get("command") in POINTER_COMMANDS | {
                "screenshot",
                "type_text",
                "press_keys",
                "paste_text",
            }:
                object_fields(body, ("command", "params"))
                if body["command"] == "screenshot" and not body["params"]:
                    # Several observers may wait while Actor inference parks
                    # the guest. Share one fresh capture instead of queuing
                    # more input operations behind the same frozen clock.
                    if self.screenshot_task is None or self.screenshot_task.done():
                        self.screenshot_task = asyncio.create_task(
                            self.desktop_command(body)
                        )
                        self.command_tasks.add(self.screenshot_task)
                        self.screenshot_task.add_done_callback(
                            self.command_tasks.discard
                        )
                    return await asyncio.shield(self.screenshot_task)
                return await self.desktop_command(body)
            sources = []

            async def run(*args, **kwargs):
                result = await self.run_guest(*args, **kwargs)
                sources.append(result["source"])
                return result

            result = await ComputerService(run).command(body)
            if sources:
                # This is the private controller CUA surface. The ordinary MCP
                # tool inside the guest uses ComputerService without metadata.
                result["source"] = sources[-1]
            return result
        except EpisodeEndedError:
            # This is a definite operation result in the CUA protocol, not an
            # ambiguous transport error which a consumer might retry.
            return {"success": False, "error": "Computer session has ended"}

    async def desktop_output(self, process, started_ns):
        """Budget actual computer progress, excluding a parked World clock."""
        task = asyncio.create_task(process.receive())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=DESKTOP_PROGRESS_POLL_SEC)
                if done:
                    return task.result()
                if self.ready().calendar.now_ns - started_ns >= 300_000_000_000:
                    raise TimeoutError(
                        "desktop capture exceeded 300 seconds of computer execution"
                    )
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def desktop_command(self, body):
        """Serialize ordinary input and fresh captures in one persona service."""
        async with self.capture_lock:
            if self.desktop_failure is not None:
                return {
                    "success": False,
                    "fatal": True,
                    "error": self.desktop_failure["message"],
                }
            guest = self.ready()
            if self.capture_process is None:
                self.capture_process = await guest.open_native_process(
                    [
                        "/usr/bin/python3",
                        "-u",
                        "/usr/local/lib/xdg-desktop-bridge/bridge.py",
                    ],
                    {
                        "PATH": "/usr/local/bin:/usr/bin:/bin",
                        "HOME": "/home/user",
                        "DISPLAY": ":0",
                    },
                    "/home/user",
                    process_user="user",
                    episode_primary=False,
                    log_dir=self.evidence_root / ("desktop-" + uuid.uuid4().hex),
                )
            process = self.capture_process
            output = bytearray()
            try:
                started_ns = guest.calendar.now_ns
                await process.send((json.dumps(body) + "\n").encode())
                while True:
                    chunk = await self.desktop_output(process, started_ns)
                    if getattr(chunk, "kind", None) == "exit" or chunk.eof:
                        raise RuntimeError("desktop capture process ended")
                    async with guest.clock.operation(
                        "capture-output:" + uuid.uuid4().hex
                    ):
                        output.extend(chunk.data)
                        if len(output) > MAX_BODY:
                            raise ValueError(
                                "desktop image exceeded its bounded buffer"
                            )
                        await process.acknowledge(chunk.receipt)
                    if output.endswith(b"\n"):
                        value = json.loads(output)
                        if body["command"] == "screenshot":
                            if (
                                value.get("retryable") is True
                                and value.get("code") == "desktop_timeout"
                            ):
                                value = await self.capture_timeout(value["error"])
                            elif value.get("success"):
                                self.capture_failures = 0
                        if value.get("fatal") is True:
                            self.desktop_failure = {
                                "command": body["command"],
                                "message": value.get("error", "Desktop worker failed"),
                            }
                        # A reaped read-only worker may report a timeout while
                        # retaining its supervisor for the next fresh capture.
                        # It has no unknown input effect and is not sticky health.
                        value["source"] = {
                            "world_time_ns": chunk.world_time_ns,
                            "receipt": chunk.receipt,
                        }
                        return value
            except BaseException as error:
                observation_timeout = (
                    isinstance(error, TimeoutError) and body["command"] == "screenshot"
                )
                if not isinstance(error, (asyncio.CancelledError, EpisodeEndedError)):
                    if not observation_timeout:
                        self.desktop_failure = {
                            "command": body["command"],
                            "message": str(error),
                        }
                self.capture_process = None
                try:
                    await process.close()
                except Exception as cleanup_error:
                    self.desktop_failure = {
                        "command": body["command"],
                        "message": "desktop worker cleanup could not be confirmed",
                    }
                    error.add_note(
                        f"Desktop cleanup failed: {type(cleanup_error).__name__}"
                    )
                    raise
                if observation_timeout:
                    return await self.capture_timeout(str(error))
                raise


class NativeGuestDaemon:
    """Bounded run-scoped HTTP connections; no ambient application/router APIs."""

    def __init__(self, service, *, token: str, cua_token: str):
        if (
            any(
                type(value) is not str or len(value) < 32
                for value in (token, cua_token)
            )
            or token == cua_token
        ):
            raise ValueError(
                "native listeners require distinct run-scoped bearer secrets"
            )
        self.service = service
        self.tokens = {"private": token, "cua": cua_token}
        self.servers = []
        self.handlers = set()

    async def listen(
        self,
        *,
        private_host="127.0.0.1",
        private_port=8766,
        cua_host="127.0.0.1",
        cua_port=8767,
    ):
        if self.servers:
            raise RuntimeError("native listeners already started")
        try:
            for surface, host, port in (
                ("private", private_host, private_port),
                ("cua", cua_host, cua_port),
            ):
                ipaddress.ip_address(host)

                async def handler(reader, writer, selected=surface):
                    task = asyncio.current_task()
                    if len(self.handlers) >= MAX_HTTP_CONNECTIONS:
                        writer.close()
                        await writer.wait_closed()
                        return
                    self.handlers.add(task)
                    try:
                        await self.serve(reader, writer, selected)
                    finally:
                        self.handlers.discard(task)

                self.servers.append(
                    await asyncio.start_server(handler, host, port, limit=16 * 1024)
                )
        except BaseException:
            for server in self.servers:
                server.close()
            for server in self.servers:
                await server.wait_closed()
            self.servers.clear()
            raise
        return {
            surface: server.sockets[0].getsockname()[:2]
            for surface, server in zip(("private", "cua"), self.servers)
        }

    async def serve(self, reader, writer, surface):
        try:
            await self._serve_request(reader, writer, surface)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def _serve_request(self, reader, writer, surface):
        status, payload, content_type = 200, None, "application/json"
        headers = {}
        path = "<unparsed>"
        request_received = False
        try:
            async with asyncio.timeout(15):
                raw = await reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("ascii").split("\r\n")
                method, path, version = lines[0].split(" ")
                if version != "HTTP/1.1" or method not in ("GET", "POST"):
                    raise ValueError("unsupported HTTP request")
                headers = {}
                for line in lines[1:-2]:
                    key, value = line.split(":", 1)
                    key = key.lower()
                    if key in headers:
                        raise ValueError("duplicate HTTP header")
                    headers[key] = value.strip()
                if "transfer-encoding" in headers:
                    raise ValueError("chunked request bodies are not accepted")
                if not hmac.compare_digest(
                    headers.get("authorization", ""), "Bearer " + self.tokens[surface]
                ):
                    status = 401
                    raise PermissionError("native listener authentication failed")
                length = int(headers.get("content-length", "0"))
                if not 0 <= length <= MAX_BODY or method == "GET" and length:
                    raise ValueError("invalid request body length")
                body = json.loads(await reader.readexactly(length)) if length else {}
            request_received = True
            workspace = self.service.workspace
            if workspace is not None:
                observation = method == "GET" and path == "/status"
                observation |= surface == "cua" and body == {
                    "command": "screenshot",
                    "params": {},
                }
                observation |= surface == "private" and path == "/evidence/read"
                observation |= surface == "private" and path == "/diagnostics/read"
                observation |= surface == "private" and path == "/workspace/files"
                if not observation and path != "/workspace/lease":
                    workspace.authorize(headers.get("x-life-fence", ""))
                if (
                    not observation
                    and workspace.failure == "execution_handoff_incomplete"
                    and (
                        surface == "cua"
                        or path
                        in {"/process/open", "/clock/begin", "/bootstrap/complete"}
                        or path.endswith("/send")
                    )
                ):
                    raise PermissionError("workspace is retiring prior execution input")
                if (
                    surface == "cua"
                    and not observation
                    and workspace.prepared
                    and workspace.active_run is None
                ):
                    raise PermissionError("desktop input requires an active execution")
            if surface == "cua":
                if method == "GET" and path == "/status":
                    payload = (
                        {"status": "ok"}
                        if self.service.status()["state"] == "ready"
                        else {"status": "unavailable"}
                    )
                elif method == "POST" and path == "/cmd":
                    operation = asyncio.create_task(self.service.cua(body))
                    self.service.command_tasks.add(operation)
                    operation.add_done_callback(self.service.command_tasks.discard)
                    operation.add_done_callback(
                        lambda done: done.exception() if not done.cancelled() else None
                    )
                    if body.get("command") == "screenshot":
                        await self.stream_screenshot(writer, operation)
                        return
                    payload = await asyncio.shield(operation)
                    content_type = "text/event-stream"
                else:
                    status = 404
                    payload = {"success": False, "error": "unknown computer endpoint"}
            elif method == "GET" and path == "/status":
                payload = self.service.status(include_output_ownership=True)
            elif method == "POST":
                if path == "/workspace/files" and self.service.workspace is not None:
                    payload = await self.service.workspace.dispatch(path, body)
                elif path.endswith("/receive") or path.endswith("/wait-exit"):
                    payload = await self.service.poll(path, body)
                elif path == "/evidence/read":
                    payload = await self.service.read_evidence(body)
                elif path == "/diagnostics/read":
                    payload = await self.service.read_diagnostics(body)
                else:
                    # Actor inference may hold a clock/input barrier longer
                    # than an HTTP deadline. Retain the same operation and
                    # return a poll receipt; never replay it as a new input.
                    operation = asyncio.create_task(self.service.mutate(path, body))
                    try:
                        payload = await asyncio.wait_for(
                            asyncio.shield(operation), MUTATION_POLL_SECONDS
                        )
                    except TimeoutError:
                        if operation.done():
                            # The poll deadline and completion can become ready
                            # together. Preserve the committed result (or the
                            # operation's actual exception), not the poll timeout.
                            payload = operation.result()
                        else:
                            operation.cancel()  # mutate shields the owned dispatch
                            try:
                                await operation
                            except asyncio.CancelledError:
                                pass
                            status = 202
                            payload = {
                                "pending": True,
                                "request_id": body["request_id"],
                            }
            else:
                status = 404
                payload = {"error": "unknown native endpoint"}
        except (ValueError, TypeError, KeyError, PermissionError) as error:
            status = status if status != 200 else 400
            payload = {
                "success": False,
                "error": "computer request was rejected"
                if surface == "cua"
                else str(error),
            }
        except (
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as error:
            if (
                isinstance(error, asyncio.IncompleteReadError)
                and not request_received
                and not error.partial
            ):
                return  # A transport can disconnect before sending a request.
            if request_received:
                import logging

                logging.getLogger(__name__).exception(
                    "Native %s operation failed at %s", surface, path
                )
                status = 504 if isinstance(error, TimeoutError) else 500
                payload = {
                    "success": False,
                    "error": "native computer operation failed"
                    if surface == "cua"
                    else str(error) or "native operation exceeded its host budget",
                }
            else:
                status, payload = (
                    408,
                    {"success": False, "error": "request budget or framing failed"},
                )
        except Exception as error:
            # Trusted host log only. Never include bearer headers or request
            # bodies; preserve the actual close/device failure before teardown.
            import logging

            logging.getLogger(__name__).exception(
                "Native %s operation failed at %s", surface, path
            )
            status = 500
            payload = {
                "success": False,
                "error": "native computer operation failed"
                if surface == "cua"
                else str(error),
            }
        # Connection is a hop-by-hop header: a reverse proxy can remove the
        # controller's explicit close request. Never spend the native admission
        # budget on idle upstream sockets after a response. Pending operations
        # retain their request identity independently of this HTTP connection.
        try:
            data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
            if content_type == "text/event-stream":
                data = b"data: " + data + b"\n\n"
            writer.write(
                f"HTTP/1.1 {status} Response\r\nContent-Type: {content_type}\r\nContent-Length: {len(data)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        except ConnectionError:
            return False

    async def stream_screenshot(self, writer, operation):
        # SSE comments keep the transport alive while the guest is parked.
        # Only the final data event is a capture result; no stale image is
        # returned as a new observation. Trial teardown owns the total lifetime.
        try:
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
            )
            while not operation.done():
                writer.write(b": pending\n\n")
                await writer.drain()
                await asyncio.wait({operation}, timeout=CUA_HEARTBEAT_SEC)
            try:
                payload = operation.result()
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "Native screenshot operation failed"
                )
                payload = {
                    "success": False,
                    "error": "native computer operation failed",
                }
            writer.write(
                b"data: "
                + json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
                + b"\n\n"
            )
            await writer.drain()
        except ConnectionError:
            pass  # The service still owns the admitted capture until it ends.
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def close(self):
        for server in self.servers:
            server.close()
        await self.service.close()
        for task in tuple(self.handlers):
            task.cancel()
        if self.handlers:
            await asyncio.gather(*tuple(self.handlers), return_exceptions=True)
        # Python 3.13 joins accepted connections as well as the listener.
        # Retire their handlers before waiting for the server to close.
        for server in self.servers:
            await server.wait_closed()
        self.servers.clear()
