"""Trusted HTTP client for one remote native guest and its causal receipts.

No endpoint here executes on the carrier host. Output reads are replayable
until an explicit ACK, while evidence reads never consume output ownership.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
import hashlib
import json
import logging
from pathlib import Path
from uuid import uuid4

import httpx

from harbor.environments.cua.cua_client import CuaClient
from harbor.models.trial.outcome import WorldEngineFaultError
from harbor_cua.native_process import (
    NativeChunk,
    NativeExitReceipt,
    NativeInputReceipt,
    NativeOutputBatch,
)

_CURRENT_FENCE = object()

# An empty gateway 502/503/504 or a lost connection carries no native receipt.
# R134 showed these clear within tens of seconds while the same guest keeps
# answering; three 50 ms retries did not span that window. Replayable requests
# keep the same frozen bytes and request_id (the daemon dedupes mutations by
# request_id), so a longer bounded window never re-executes an operation.
_FAST_RETRIES = 2
_GATEWAY_RETRY_BUDGET_SEC = 60.0
_GATEWAY_RETRY_MAX_DELAY_SEC = 5.0


_PROCESS_CLOSE_BUDGET_SEC = 90


class _RetiringResponseStream(httpx.AsyncByteStream):
    """Retire an intermediary error connection before returning it to its pool."""

    def __init__(self, stream, network):
        self.stream, self.network = stream, network

    async def __aiter__(self):
        async for chunk in self.stream:
            yield chunk

    async def aclose(self):
        try:
            await self.network.aclose()
        finally:
            await self.stream.aclose()


class _NativeTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        network = response.extensions.get("network_stream")
        if response.status_code not in (200, 202) and network is not None:
            # An intermediary may advertise keepalive for a failed upstream.
            # Close before the response stream releases its pool reservation;
            # another concurrent native RPC must not inherit that connection.
            response.stream = _RetiringResponseStream(response.stream, network)
        return response


class NativeGuestError(WorldEngineFaultError):
    def __init__(self, message, *, diagnostics=None):
        self.diagnostics = diagnostics
        if diagnostics is not None:
            message += "; " + json.dumps(diagnostics, sort_keys=True)
        super().__init__(
            message, code="native_guest_runtime_failed", phase="native_guest_runtime"
        )


def _world(value):
    if type(value) is not int or value < 0:
        raise NativeGuestError("native source omitted its World timestamp")
    return value


def _input(value):
    if type(value) is not dict or set(value) != {"world_time_ns", "receipt"}:
        raise NativeGuestError("invalid native input receipt")
    if type(value["receipt"]) not in (str, int):
        raise NativeGuestError("invalid native receipt identity")
    return NativeInputReceipt(_world(value["world_time_ns"]), value["receipt"])


def _exit(value):
    if (
        type(value) is not dict
        or set(value)
        != {
            "world_time_ns",
            "receipt",
            "returncode",
            "kind",
            "finalization_world_time_ns",
        }
        or value["kind"] != "exit"
        or type(value["returncode"]) is not int
    ):
        raise NativeGuestError("invalid native exit receipt")
    if type(value["receipt"]) not in (str, int):
        raise NativeGuestError("invalid native exit identity")
    final = value["finalization_world_time_ns"]
    if final is not None:
        _world(final)
        if final < _world(value["world_time_ns"]):
            raise NativeGuestError("native finalization precedes root exit")
    return NativeExitReceipt(
        _world(value["world_time_ns"]),
        value["receipt"],
        value["returncode"],
        finalization_world_time_ns=final,
    )


async def _complete(task):
    task = asyncio.ensure_future(task)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _complete_cancellable(task, *, cleanup=None):
    """Wait for a mutation without making caller cancellation unbounded.

    A late successful result is handed to ``cleanup`` so the operation may
    finish on the native side without leaking the process it eventually opens.
    """
    task = asyncio.ensure_future(task)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if cleanup is not None:

            def discard_late_result(completed):
                try:
                    value = completed.result()
                except BaseException:
                    return
                try:
                    asyncio.create_task(cleanup(value))
                except RuntimeError:
                    pass

            task.add_done_callback(discard_late_result)
        raise


class NativeClock:
    def __init__(self, client, *, epoch_ns, world_resolution_ns):
        self.client = client
        self.epoch_ns = _world(epoch_ns)
        if type(world_resolution_ns) is not int or world_resolution_ns < 1:
            raise NativeGuestError("native clock omitted its authoritative resolution")
        self.world_resolution_ns = world_resolution_ns

    async def transition(self, operation, identity):
        if operation not in {"begin", "begin_io", "finish"}:
            raise ValueError("unsupported native clock transition")
        params = {"identity": identity}
        if operation != "finish":
            params["atomic"] = operation == "begin_io"
        return _input(
            await self.client._request(
                "/clock/" + ("finish" if operation == "finish" else "begin"), params
            )
        )

    @asynccontextmanager
    async def operation(self, identity, *, atomic=False):
        admission = asyncio.create_task(
            self.transition("begin_io" if atomic else "begin", identity)
        )
        try:
            receipt = await asyncio.shield(admission)
        except asyncio.CancelledError:
            try:
                await _complete(admission)
            finally:
                if (
                    admission.done()
                    and not admission.cancelled()
                    and admission.exception() is None
                ):
                    await _complete(self.transition("finish", identity))
            raise
        try:
            yield receipt
        finally:
            await _complete(self.transition("finish", identity))

    async def abort(self, error):
        await self.client.abort(str(error))


class NativeProcess:
    def __init__(self, client, value):
        self.client = client
        self.output_mode = None
        self._buffered_batch = None
        self._batch_leases = {}
        self._batch_returns = {}
        self._batch_fences = {}
        self._batch_claims = set()
        self._closing = False
        self.process_id, self.log_id = value["process_id"], value["log_id"]
        if type(value["pid"]) is not int or value["pid"] <= 0:
            raise NativeGuestError("native process omitted its guest PID")
        self.pid, self.returncode = value["pid"], None
        self.clock = NativeClock(
            client,
            epoch_ns=value["epoch_ns"],
            world_resolution_ns=value["world_resolution_ns"],
        )
        self.sequence = 0
        self.outstanding = None
        self.terminal = None
        self.read_lock = asyncio.Lock()
        self.input_lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.closed = False
        self.input_receipts = {}

    def _path(self, operation):
        return "/process/" + self.process_id + "/" + operation

    async def send(self, data: bytes):
        if type(data) is not bytes or not data:
            raise ValueError("native process stdin requires nonempty bytes")

        async def send():
            async with self.input_lock:
                value = await self.client._request(
                    self._path("send"), {"data_b64": base64.b64encode(data).decode()}
                )
                result = _input(value)
                self.input_receipts[result.receipt] = result
                return result

        return await _complete(send())

    async def end_input(self):
        async def close_input():
            async with self.input_lock:
                return _input(await self.client._request(self._path("end-input"), {}))

        return await _complete(close_input())

    async def receive(self):
        async with self.read_lock:
            self._select_output_mode("frames")
            if self.closed:
                raise NativeGuestError("native process is retired")
            if self.outstanding is not None:
                raise NativeGuestError("previous native chunk still requires ACK")
            if self.terminal is not None:
                return self.terminal
            while True:
                response = await self.client._request(
                    self._path("receive"),
                    {"sequence": self.sequence, "wait_seconds": 20},
                    mutation=False,
                )
                if (
                    response.get("sequence") != self.sequence
                    or type(response.get("pending")) is not bool
                ):
                    raise NativeGuestError("native output cursor changed")
                if response["pending"]:
                    continue
                value = response["output"]
                if value.get("kind") == "exit":
                    self.terminal = _exit(value)
                    if self.terminal.finalization_world_time_ns is not None:
                        self.client.terminal = True
                    self.returncode = self.terminal.returncode
                    return self.terminal
                if (
                    set(value)
                    != {
                        "kind",
                        "data_b64",
                        "receipt",
                        "world_time_ns",
                        "eof",
                        "returncode",
                    }
                    or value["kind"] != "chunk"
                    or type(value["receipt"]) is not int
                    or type(value["eof"]) is not bool
                ):
                    raise NativeGuestError("invalid native stdout chunk")
                data = base64.b64decode(value["data_b64"], validate=True)
                self.outstanding = value["receipt"]
                return NativeChunk(
                    data,
                    self.outstanding,
                    _world(value["world_time_ns"]),
                    eof=value["eof"],
                    returncode=value["returncode"],
                )

    async def acknowledge(self, receipt):
        self._select_output_mode("frames")

        async def acknowledge():
            if self.outstanding is None or receipt != self.outstanding:
                raise NativeGuestError("ACK does not belong to this native channel")
            value = await self.client._request(
                self._path("ack"), {"sequence": self.sequence, "receipt": receipt}
            )
            if value != {"acknowledged": True}:
                raise NativeGuestError("native device did not confirm output return")
            self.outstanding = None
            self.sequence += 1

        await _complete(acknowledge())

    def _select_output_mode(self, mode):
        if self.output_mode not in (None, mode):
            raise NativeGuestError(
                "native output already has a different consumer mode"
            )
        self.output_mode = mode

    async def receive_batch(self):
        async with self.read_lock:
            self._select_output_mode("batches")
            if self.closed or self._closing:
                raise NativeGuestError("native process is retired")
            if self._buffered_batch is not None:
                batch, self._buffered_batch = self._buffered_batch, None
                return batch
            if self.terminal is not None:
                return NativeOutputBatch((self.terminal,), None, None)
            lease_id = uuid4().hex
            claim_fence = self.client.http.headers.get("X-Life-Fence")

            async def claim():
                value = await self.client._request(
                    self._path("claim-output"),
                    {
                        "sequence": self.sequence,
                        "lease_id": lease_id,
                        "wait_seconds": 20,
                    },
                    fence=claim_fence,
                )
                if value == {"pending": True, "sequence": self.sequence}:
                    return
                if (
                    set(value)
                    != {
                        "pending",
                        "sequence",
                        "next_sequence",
                        "lease_id",
                        "admission",
                        "outputs",
                    }
                    or value["pending"] is not False
                    or type(value["sequence"]) is not int
                    or type(value["next_sequence"]) is not int
                    or value["sequence"] != self.sequence
                    or not isinstance(value["outputs"], list)
                    or not 1 <= len(value["outputs"]) <= 128
                    or value["next_sequence"] != self.sequence + len(value["outputs"])
                ):
                    raise NativeGuestError(
                        "native output batch changed its cursor or bounds"
                    )
                outputs = []
                size = 0
                for index, output in enumerate(value["outputs"]):
                    if type(output) is not dict:
                        raise NativeGuestError("native batch frame must be an object")
                    if output.get("kind") == "exit":
                        decoded = _exit(output)
                        if index != len(value["outputs"]) - 1:
                            raise NativeGuestError(
                                "native output follows its exit receipt"
                            )
                    else:
                        if (
                            set(output)
                            != {
                                "kind",
                                "data_b64",
                                "receipt",
                                "world_time_ns",
                                "eof",
                                "returncode",
                            }
                            or output["kind"] != "chunk"
                            or type(output["receipt"]) is not int
                            or type(output["eof"]) is not bool
                            or output["eof"]
                            and index != len(value["outputs"]) - 1
                        ):
                            raise NativeGuestError("invalid native batch frame")
                        data = base64.b64decode(output["data_b64"], validate=True)
                        size += len(data)
                        decoded = NativeChunk(
                            data,
                            output["receipt"],
                            _world(output["world_time_ns"]),
                            eof=output["eof"],
                            returncode=output["returncode"],
                        )
                    outputs.append(decoded)
                if size > 1024 * 1024:
                    raise NativeGuestError(
                        "native output batch exceeded its byte budget"
                    )
                pure_exit = len(outputs) == 1 and isinstance(
                    outputs[0], NativeExitReceipt
                )
                if pure_exit:
                    if value["lease_id"] is not None or value["admission"] is not None:
                        raise NativeGuestError(
                            "native exit-only batch has an unexpected owner"
                        )
                    admission = None
                else:
                    if value["lease_id"] != lease_id:
                        raise NativeGuestError("native output batch ownership changed")
                    admission = _input(value["admission"])
                    if admission.receipt != "output-batch:" + lease_id:
                        raise NativeGuestError(
                            "native batch admission belongs to another lease"
                        )
                batch = NativeOutputBatch(tuple(outputs), value["lease_id"], admission)
                if not pure_exit:
                    self._batch_leases[lease_id] = batch
                    self._batch_fences[lease_id] = claim_fence
                self.sequence = value["next_sequence"]
                if isinstance(outputs[-1], NativeExitReceipt):
                    self.terminal = outputs[-1]
                    self.returncode = self.terminal.returncode
                    if self.terminal.finalization_world_time_ns is not None:
                        self.client.terminal = True
                # Registration precedes the cancellation boundary. A cancelled
                # caller retains the same undelivered batch until resume/close.
                self._buffered_batch = batch

            while self._buffered_batch is None:
                if self.closed or self._closing:
                    raise NativeGuestError("native process is retiring its output")
                operation = asyncio.create_task(claim())
                self._batch_claims.add(operation)
                try:
                    await _complete(operation)
                finally:
                    if operation.done():
                        self._batch_claims.discard(operation)
            batch, self._buffered_batch = self._buffered_batch, None
            return batch

    async def release_batch(self, lease_id):
        self._select_output_mode("batches")
        if lease_id not in self._batch_returns:
            if lease_id not in self._batch_leases:
                raise NativeGuestError(
                    "native batch lease does not belong to this consumer"
                )

            async def release():
                result = await self.client._request(
                    self._path("release-output"),
                    {"lease_id": lease_id},
                    fence=self._batch_fences[lease_id],
                )
                if result != {"released": True, "lease_id": lease_id}:
                    raise NativeGuestError("native batch release receipt changed")
                del self._batch_leases[lease_id]
                del self._batch_fences[lease_id]

            self._batch_returns[lease_id] = asyncio.create_task(release())
        await _complete(self._batch_returns[lease_id])

    async def wait_exit(self):
        if self.terminal is not None:
            return self.terminal
        while True:
            response = await self.client._request(
                self._path("wait-exit"), {"wait_seconds": 20}, mutation=False
            )
            if type(response.get("pending")) is not bool:
                raise NativeGuestError("invalid native exit poll")
            if not response["pending"]:
                value = _exit(response["output"])
                if value.finalization_world_time_ns is not None:
                    self.client.terminal = True
                self.returncode = value.returncode
                # Do not replace receive's queued stdout/exit ordering.
                return value

    async def close(self, *, force=False):
        if type(force) is not bool:
            raise ValueError("native force-close requires an explicit boolean")

        async def close():
            async with self.close_lock:
                if self.closed:
                    return self.terminal
                self._closing = True
                # A claim is owned from submission, before its HTTP request
                # reaches the daemon's cursor lock. Closing over a delayed
                # claim makes that committed mutation arrive after retirement
                # and fail the entire guest. Stop new claims and join issued
                # ones before sending close; their polls are already bounded.
                # Keep published batch leases until the process is reaped.
                if self._batch_claims:
                    await asyncio.wait(tuple(self._batch_claims))
                result = _exit(
                    await self.client._request(
                        self._path("close"), {"force": True} if force else {}
                    )
                )
                self.outstanding = None
                self.terminal = result
                if result.finalization_world_time_ns is not None:
                    self.client.terminal = True
                self.returncode = result.returncode
                for lease_id in tuple(self._batch_leases):
                    await self.release_batch(lease_id)
                self._buffered_batch = None
                self.closed = True
                return result

        return await _complete(close())


class NativeGuestClient:
    def __init__(
        self,
        base_url,
        *,
        token,
        run_id,
        request_timeout=90,
        transport=None,
        carrier_loss_check: Callable[
            [NativeGuestError], Awaitable[WorldEngineFaultError | None]
        ]
        | None = None,
    ):
        if type(token) is not str or len(token) < 32:
            raise ValueError("native bridge requires a run-scoped bearer")
        self.run_id = run_id
        self.request_timeout = request_timeout
        self.http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": "Bearer " + token},
            timeout=httpx.Timeout(request_timeout, connect=10),
            follow_redirects=False,
            trust_env=False,
            transport=transport
            if transport is not None
            else _NativeTransport(
                trust_env=False,
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=0,
                ),
            ),
        )
        self._status_task = None
        self._status_waiters = 0
        self.clock = None
        self.terminal = False
        self.processes = {}
        self._carrier_loss_check = carrier_loss_check
        self._carrier_failure: WorldEngineFaultError | None = None

    async def prepare_workspace(self):
        result = await self._request("/workspace/ready", {})
        if result.get("state") != "ready" or result.get("active_run") is not None:
            raise NativeGuestError("workspace readiness receipt is invalid")
        return result

    async def lease_workspace(self, fence, seconds):
        value = await self._request(
            "/workspace/lease", {"fence": fence, "seconds": seconds}
        )
        if value.get("fence") != fence:
            raise NativeGuestError("workspace controller fence changed")
        self.http.headers["X-Life-Fence"] = str(fence)
        return value

    async def interrupt_workspace_run(self, run_id):
        value = await self._request("/workspace/interrupt", {"run_id": run_id})
        if (
            value.get("previous_work_reaped") is not True
            or value.get("active_run") is not None
        ):
            raise NativeGuestError("workspace execution input remains uncertain")
        self.terminal = False
        return value

    async def begin_workspace_run(self, run_id):
        result = await self._request("/workspace/begin", {"run_id": run_id})
        if result.get("state") != "busy" or result.get("active_run") != run_id:
            raise NativeGuestError("workspace execution binding is invalid")
        self.terminal = False
        return result

    async def finish_workspace_run(self, run_id):
        result = await self._request("/workspace/finish", {"run_id": run_id})
        if (
            result.get("state") != "ready"
            or result.get("previous_work_reaped") is not True
            or result.get("active_run") is not None
        ):
            raise NativeGuestError("workspace execution retirement is incomplete")
        self.terminal = False
        return result

    async def _request(
        self, path, params=None, *, mutation=True, get=False, fence=_CURRENT_FENCE
    ):
        if self._carrier_failure is not None:
            raise self._carrier_failure
        try:
            # HTTP 202 is an owned pending mutation, not a new attempt. Close
            # must nevertheless have one total deadline, including every poll
            # and the HTTP send itself, so teardown can reclaim a failed guest.
            deadline = (
                _PROCESS_CLOSE_BUDGET_SEC
                if path.startswith("/process/") and path.endswith("/close")
                else None
            )
            try:
                async with asyncio.timeout(deadline):
                    return await self._request_receipt(
                        path, params, mutation=mutation, get=get, fence=fence
                    )
            except TimeoutError as error:
                raise NativeGuestError(
                    "native process close exceeded its retirement budget",
                    diagnostics={
                        "run_id": self.run_id,
                        "path": path,
                        "cause": "process_close_deadline",
                    },
                ) from error
        except NativeGuestError as error:
            if (
                self._carrier_loss_check is not None
                and error.diagnostics is not None
                and error.diagnostics.get("http_status") == 404
            ):
                try:
                    failure = await self._carrier_loss_check(error)
                except Exception as diagnostic_error:
                    # Diagnosis cannot replace the original data-plane failure.
                    error.add_note(
                        "Nex loss inspection failed: " + type(diagnostic_error).__name__
                    )
                else:
                    if failure is not None:
                        self._carrier_failure = failure
                        raise failure
            raise

    async def _request_receipt(
        self, path, params=None, *, mutation=True, get=False, fence=_CURRENT_FENCE
    ):
        request_id = uuid4().hex if mutation else None
        body = {"request_id": request_id, "params": params} if mutation else params
        # Freeze bytes, authorization and Workspace fence once. A caller may
        # mutate its params or a newer controller may update the client while
        # this operation is in flight; neither can change a receipt retry.
        request = self.http.build_request(
            "GET" if get else "POST", path, json=None if get else body
        )
        if fence is not _CURRENT_FENCE:
            if fence is None:
                request.headers.pop("X-Life-Fence", None)
            elif type(fence) is str:
                request.headers["X-Life-Fence"] = fence
            else:
                raise ValueError("native request fence must be a string or absent")
        # One request per connection. R133 keep-alive raised empty 502s from
        # the Nex service entry (0 in R131/R132, 141 attempts in R133): a pooled
        # connection can outlive the daemon's idle close or the relay channel.
        # A fresh connection per request also makes each receipt retry use a
        # new path instead of the same stale one.
        request.headers["Connection"] = "close"
        identity = {
            "run_id": self.run_id,
            "method": request.method,
            "path": path,
            "request_id": request_id,
            "sequence": params.get("sequence") if isinstance(params, dict) else None,
        }
        replayable = (
            mutation
            or (get and path == "/status")
            or (
                not get
                and (
                    path.endswith(("/receive", "/wait-exit"))
                    or path == "/evidence/read"
                )
            )
        )
        attempt = 0
        loop = asyncio.get_running_loop()
        retry_deadline = loop.time() + _GATEWAY_RETRY_BUDGET_SEC

        def retry_delay():
            """Fast retries first, then bounded backoff inside the gateway budget."""
            if attempt < _FAST_RETRIES:
                return 0.05
            delay = min(
                _GATEWAY_RETRY_MAX_DELAY_SEC, 0.5 * 2 ** (attempt - _FAST_RETRIES)
            )
            remaining = retry_deadline - loop.time()
            return delay if remaining > delay else None

        def diagnostics(response=None, *, cause=None):
            value = {**identity, "attempt": attempt + 1}
            if response is not None:
                value.update(
                    http_status=response.status_code,
                    content_type=response.headers.get("content-type", ""),
                    body_bytes=len(response.content),
                    body_sha256=hashlib.sha256(response.content).hexdigest(),
                )
            if cause is not None:
                value["cause"] = cause
            return value

        # The native server retains mutations by request_id and output by
        # cursor until ACK. Retry those exact reads of an owned result only;
        # never make a fresh native input/spawn/ACK to repair a lost response.
        while True:
            try:
                response = await self.http.send(request)
            except httpx.TransportError as error:
                detail = diagnostics(cause=type(error).__name__)
                delay = retry_delay() if replayable else None
                if delay is None:
                    raise NativeGuestError(
                        "native bridge transport failed", diagnostics=detail
                    ) from error
                logging.getLogger(__name__).debug("Retrying native receipt: %s", detail)
                attempt += 1
                await asyncio.sleep(delay)
                continue
            try:
                value = response.json()
                malformed = False
            except ValueError:
                value, malformed = None, True
            # 408 is the daemon's pre-dispatch framing rejection. The private
            # daemon emits JSON even for an executed operation's 504/500. A
            # non-JSON 502/503/504 instead lacks a native execution receipt;
            # recover by consulting the *same* owned operation, boundedly.
            framing = response.status_code == 408
            gateway = response.status_code in (502, 503, 504) and malformed
            # 408 keeps its original short bound; gateway faults use the budget.
            delay = (
                (0.05 if attempt < _FAST_RETRIES else None)
                if framing
                else retry_delay()
                if gateway
                else None
            )
            if replayable and delay is not None:
                logging.getLogger(__name__).debug(
                    "Retrying native receipt: %s", diagnostics(response)
                )
                attempt += 1
                await asyncio.sleep(delay)
                continue
            if malformed:
                raise NativeGuestError(
                    f"native bridge {path} returned HTTP {response.status_code} with malformed JSON",
                    diagnostics=diagnostics(response),
                )
            if type(value) is not dict:
                raise NativeGuestError(
                    "native bridge response must be an object",
                    diagnostics=diagnostics(response),
                )
            if response.status_code in (200, 202) and (
                response.headers.get("content-type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
                != "application/json"
            ):
                raise NativeGuestError(
                    "native bridge returned an unexpected content type",
                    diagnostics=diagnostics(response),
                )
            if response.status_code == 202:
                if not mutation or value != {
                    "pending": True,
                    "request_id": identity["request_id"],
                }:
                    raise NativeGuestError(
                        "native operation poll identity changed",
                        diagnostics=diagnostics(response),
                    )
                attempt = 0
                continue
            if response.status_code != 200:
                reason = str(value.get("error", "native bridge rejected operation"))
                bearer = request.headers.get("Authorization", "").removeprefix(
                    "Bearer "
                )
                if bearer:
                    reason = reason.replace(bearer, "[redacted]")
                # I-4: claim-output is cursor-idempotent (self.sequence). Retry
                # transient daemon/channel disconnects with bounded exponential
                # backoff, while failing closed immediately when the guest
                # session has permanently ended.
                transient_claim_disconnect = (
                    response.status_code in (500, 502, 503, 504)
                    and path.endswith("/claim-output")
                    and "Computer session has ended" not in reason
                    and any(
                        marker in reason
                        for marker in (
                            "native process channel failed",
                            "native device disconnected",
                            "Native runtime is unavailable",
                            "channel closed",
                            "BrokenPipeError",
                            "ConnectionResetError",
                        )
                    )
                )
                if transient_claim_disconnect:
                    delay = retry_delay()
                    if delay is not None:
                        logging.getLogger(__name__).warning(
                            "Retrying transient native %s HTTP %d (attempt %d): %s",
                            path,
                            response.status_code,
                            attempt + 1,
                            reason[:240],
                        )
                        attempt += 1
                        await asyncio.sleep(delay)
                        continue
                raise NativeGuestError(
                    f"native bridge {path} returned HTTP {response.status_code}: "
                    + reason[:1024],
                    diagnostics=diagnostics(response),
                )
            return value

    async def start(self):
        value = await self._request("/start", {})
        self._status(value)
        self.clock = NativeClock(
            self,
            epoch_ns=value["epoch_ns"],
            world_resolution_ns=value["world_resolution_ns"],
        )
        return value

    def _status(self, value):
        if value.get("run_id") != self.run_id:
            raise NativeGuestError("native listener belongs to another run")
        if (
            type(value.get("capabilities")) is not list
            or "native_output_batches" not in value["capabilities"]
        ):
            raise NativeGuestError(
                "native bundle lacks required native_output_batches capability; "
                "publish the matching Harbor and native runtime before preparing a run"
            )
        return value

    async def status(self, *, fresh=False):
        # Native health, deadline and desktop monitors start together. Share
        # only their in-flight read: never cache a World timestamp or terminal
        # state for a later poll. Cancelling one observer cannot cancel others.
        if fresh:
            # A caller that just mutated state (bootstrap) must not join a read
            # that was dispatched before its mutation committed.
            return self._status(
                await self._request("/status", mutation=False, get=True)
            )
        task = self._status_task
        if task is None or task.done():
            task = asyncio.create_task(
                self._request("/status", mutation=False, get=True)
            )
            self._status_task = task
            self._status_waiters = 0
        self._status_waiters += 1
        try:
            return self._status(await asyncio.shield(task))
        finally:
            # Waiters count only the request currently published in the slot.
            if self._status_task is task:
                self._status_waiters -= 1
                if not self._status_waiters and not task.done():
                    # Unpublish before cancelling, so a concurrent observer
                    # starts a fresh read instead of inheriting this cancel.
                    self._status_task = None
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

    async def read_diagnostic_log(self, name, offset, length, identity, *, seal=False):
        """Read an allowlisted host log without admitting guest or World work."""
        return await self._request(
            "/diagnostics/read",
            {
                "name": name,
                "offset": offset,
                "length": length,
                "identity": identity,
                "seal": seal,
            },
            mutation=False,
        )

    async def agent_census(self):
        """Read-only census of the agent cgroups (I-17 condition 4)."""
        return await self._request("/agent/census", {})

    async def agent_exit_wait(self, pids):
        """Resolve when one of these agent processes exits (I-17)."""
        return await self._request("/agent/exit-wait", {"pids": list(pids)})

    async def open_native_process(
        self,
        argv,
        env,
        cwd,
        process_user=None,
        log_dir=None,
        *,
        episode_primary=False,
        unrestricted_work=False,
    ):
        params = {
            "argv": argv,
            "env": env,
            "cwd": cwd,
            "process_user": process_user,
            "episode_primary": episode_primary,
            "unrestricted_work": unrestricted_work,
        }
        if log_dir is not None:
            params["log_id"] = Path(log_dir).name

        async def open_process():
            value = await self._request("/process/open", params)
            process = NativeProcess(self, value)
            self.processes[process.process_id] = process
            return process

        async def cleanup_late_process(process):
            self.processes.pop(process.process_id, None)
            await process.close(force=True)

        return await _complete_cancellable(open_process(), cleanup=cleanup_late_process)

    async def complete_bootstrap(self, process, receipt):
        if (
            process.process_id not in self.processes
            or receipt.receipt not in process.input_receipts
        ):
            raise NativeGuestError("bootstrap requires this run's actual native input")
        return await self._request(
            "/bootstrap/complete",
            {"process_id": process.process_id, "receipt": receipt.receipt},
        )

    async def configure_products(self, params):
        value = await self._request("/bootstrap/configure", params)
        fields = (
            {"configured", "native_software"}
            if "native_software" in params
            else {"configured"}
        )
        if (
            type(value) is not dict
            or set(value) != fields
            or value.get("configured") is not True
        ):
            raise NativeGuestError("native product setup did not complete")
        return value

    async def read_evidence(self, log_id, name, *, offset=0, length=4 * 1024 * 1024):
        value = await self._request(
            "/evidence/read",
            {"log_id": log_id, "name": name, "offset": offset, "length": length},
            mutation=False,
        )
        data = base64.b64decode(value["content_b64"], validate=True)
        if len(data) != value["length"]:
            raise NativeGuestError("native evidence length changed in transit")
        return data

    async def snapshot_file(self, path, maximum_bytes):
        value = await self._request(
            "/snapshot/read", {"path": path, "maximum_bytes": maximum_bytes}
        )
        self._validate_snapshot(value, "file")
        return value

    @staticmethod
    def _validate_snapshot(value, field):
        if type(value) is not dict or set(value) != {field, "cut"}:
            raise NativeGuestError("native snapshot omitted its frozen cut")
        cut = value["cut"]
        if type(cut) is not dict or set(cut) != {
            "observed_exit_ns",
            "users_frozen_ns",
            "filesystem_frozen_ns",
            "receipt_world_time_ns",
            "receipt",
            "finalization_world_time_ns",
        }:
            raise NativeGuestError("native snapshot has an invalid freeze receipt")
        stamps = [
            cut[key]
            for key in (
                "observed_exit_ns",
                "users_frozen_ns",
                "filesystem_frozen_ns",
                "receipt_world_time_ns",
                "finalization_world_time_ns",
            )
        ]
        if (
            any(type(stamp) is not int or stamp < 0 for stamp in stamps)
            or not max(stamps[:2]) <= stamps[2] <= stamps[3] <= stamps[4]
        ):
            raise NativeGuestError("native snapshot cut is not causally ordered")
        return value

    async def snapshot_discover(self, path, policy):
        value = await self._request(
            "/snapshot/discover", {"path": path, "policy": policy}
        )
        self._validate_snapshot(value, "listing")
        return value

    async def snapshot_directory(self, path):
        value = await self._request("/snapshot/archive", {"path": path})
        self._validate_snapshot(value, "archive")
        return value

    async def snapshot_stat(self, path):
        value = await self._request("/snapshot/stat", {"path": path})
        self._validate_snapshot(value, "entry")
        if value["entry"] not in [
            {"kind": kind}
            for kind in ("file", "directory", "missing", "unreadable", "unsafe_path")
        ]:
            raise NativeGuestError("native snapshot returned invalid path metadata")
        return value

    async def abort(self, message):
        return await self._request("/abort", {"message": message})

    async def close(self):
        return await _complete(self._request("/close", {}))

    async def aclose(self):
        task = self._status_task
        self._status_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass  # The status observers own any native failure.
        await self.http.aclose()


class NativeCuaClient(CuaClient):
    """The native computer facade retains the ordinary CUA /status + /cmd API."""

    def __init__(self, base_url, *, token, **kwargs):
        super().__init__(base_url, **kwargs)
        if type(token) is not str or len(token) < 32:
            raise ValueError("computer facade requires its run-scoped bearer")
        self._native_token = token

    async def _http(self):
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = httpx.AsyncClient(
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": "Bearer " + self._native_token,
                        },
                        timeout=httpx.Timeout(
                            self._connect_timeout_sec, connect=self._connect_timeout_sec
                        ),
                        trust_env=False,
                        follow_redirects=False,
                    )
        return self._client
