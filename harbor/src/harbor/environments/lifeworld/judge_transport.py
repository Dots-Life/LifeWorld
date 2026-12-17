"""Cancellable HTTP ownership for the synchronous LifeWorld rubric evaluator.

Scoring and evidence parsing stay on the verifier executor. Its model requests
run on the Trial loop, so cancellation closes their sockets before the scorer
joins. No network thread can outlive its Trial or start another rubric after stop.
"""

import asyncio
import json
from concurrent.futures import CancelledError as FutureCancelledError
from email.message import Message
import threading
import time
import urllib.error
from uuid import uuid4

import httpx

from .judge_stream import IncompleteJudgeStream, read_chat_completion

MAX_TRANSPORT_ATTEMPTS = 7
RETRY_BACKOFF_SECONDS = (1, 2, 4, 8, 16, 30)
READ_IDLE_TIMEOUT_SEC = 180
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}


class OwnedJudgeTransport:
    def __init__(self, *, termination_path=None, trial=None, model=None):
        self._loop = asyncio.get_running_loop()
        self._cancelled = threading.Event()
        self._active = set()
        self._requests = {}
        self._cancellations = []
        self._termination_path = termination_path
        self._trial, self._model = trial, model
        self._client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
        )

    async def __aenter__(self):
        await self._client.__aenter__()
        return self

    def cancel(self):
        """Called by the owning loop before joining the cancelled scorer."""
        self._cancelled.set()
        for task in tuple(self._active):
            self._record_cancellation(task, "judge_controller_cancelled")
            task.cancel()

    def _record_cancellation(self, task, reason):
        row = self._requests.get(task)
        if row is not None and not row.get("cancellation"):
            row["cancellation"] = {"reason": reason, "requested_at": time.time()}

    async def __aexit__(self, *exc):
        self.cancel()

        async def close():
            if self._active:
                await asyncio.gather(*self._active, return_exceptions=True)
            await self._client.aclose()

        closing = asyncio.create_task(close())
        cancelled = False
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                cancelled = True
        closing.result()
        if self._termination_path is not None and self._cancellations:
            from .model_gateway import _append_judge_terminations

            _append_judge_terminations(
                self._termination_path,
                self._trial,
                self._model,
                self._cancellations,
                joined_at=time.time(),
            )
        if cancelled:
            raise asyncio.CancelledError

    def read_response(self, request, timeout, attempts):
        """Only the verifier executor may call this synchronous interface."""
        if self._cancelled.is_set():
            raise asyncio.CancelledError
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            raise RuntimeError("Judge HTTP bridge must run on the verifier executor")
        future = asyncio.run_coroutine_threadsafe(
            self._read_response(request, timeout, attempts), self._loop
        )
        try:
            return future.result()
        except FutureCancelledError as error:
            raise asyncio.CancelledError from error

    async def _read_response(self, request, timeout, attempts):
        # A submission queued just before cancel() must never open a socket.
        if self._cancelled.is_set():
            raise asyncio.CancelledError
        task = asyncio.current_task()
        assert task is not None
        self._active.add(task)
        owned = {"attempts": attempts}
        self._requests[task] = owned
        # Register before asyncio.timeout's cancellation callback: the receipt
        # must precede socket cancellation, not be inferred after the failure.
        timer = self._loop.call_later(
            timeout, self._record_cancellation, task, "judge_deadline"
        )
        try:
            async with asyncio.timeout(timeout):
                return await self._request_attempts(request, timeout, attempts)
        finally:
            timer.cancel()
            if owned.get("cancellation"):
                current = attempts[-1] if attempts else {}
                if current.get("controller_call_id"):
                    self._cancellations.append(
                        {
                            **owned["cancellation"],
                            "controller_call_id": current["controller_call_id"],
                            "request_id": current.get("request_id", ""),
                        }
                    )
            self._requests.pop(task, None)
            self._active.discard(task)

    async def _request_attempts(self, request, timeout, attempts):
        deadline = time.monotonic() + timeout
        for index in range(MAX_TRANSPORT_ATTEMPTS):
            retry_delay = RETRY_BACKOFF_SECONDS[
                min(index, len(RETRY_BACKOFF_SECONDS) - 1)
            ]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Judge transport exhausted its total deadline")
            started = time.monotonic()
            row = {
                "attempt": len(attempts) + 1,
                "elapsed_sec": 0.0,
                "status": None,
                "request_id": "",
                "controller_call_id": str(uuid4()),
                "error": "",
            }
            attempts.append(row)
            try:
                async with self._client.stream(
                    request.get_method(),
                    request.full_url,
                    content=request.data,
                    headers={
                        **dict(request.header_items()),
                        "x-lifeworld-judge-call-id": row["controller_call_id"],
                    },
                    timeout=min(READ_IDLE_TIMEOUT_SEC, remaining),
                ) as response:
                    row["status"] = response.status_code
                    row["request_id"] = response.headers.get(
                        "x-request-id", response.headers.get("request-id", "")
                    )
                    if response.is_error:
                        headers = Message()
                        for name, value in response.headers.multi_items():
                            headers[name] = value
                        # Retain bounded provider error types, not credentials,
                        # request bodies or a potentially unbounded proxy page.
                        error_body = bytearray()
                        async for chunk in response.aiter_bytes():
                            error_body.extend(chunk[: 16384 - len(error_body)])
                            if len(error_body) >= 16384:
                                break
                        try:
                            detail = json.loads(error_body).get("error", {})
                            if isinstance(detail, dict):
                                row["provider_error"] = {
                                    key: str(detail[key])[:128]
                                    for key in ("type", "code")
                                    if detail.get(key) is not None
                                }
                        except (ValueError, AttributeError):
                            pass
                        retry_after = response.headers.get("retry-after", "")
                        if retry_after.isdecimal():
                            retry_delay = max(retry_delay, int(retry_after))
                        reason = response.reason_phrase
                        if row.get("provider_error"):
                            reason += " " + json.dumps(row["provider_error"])
                        raise urllib.error.HTTPError(
                            request.full_url,
                            response.status_code,
                            reason,
                            headers,
                            None,
                        )
                    if json.loads(request.data or b"{}").get("stream") is True:
                        if not response.headers.get("content-type", "").startswith(
                            "text/event-stream"
                        ):
                            raise urllib.error.URLError(
                                "Judge requested streaming but received no SSE response"
                            )
                        return await read_chat_completion(response)
                    return await response.aread()
            except urllib.error.HTTPError as error:
                row["error"] = f"HTTP {error.code}"
                error.close()
                if (
                    error.code not in TRANSIENT_HTTP
                    or index + 1 == MAX_TRANSPORT_ATTEMPTS
                ):
                    raise
            except (httpx.TransportError, IncompleteJudgeStream) as error:
                row["error"] = type(error).__name__
                if index + 1 == MAX_TRANSPORT_ATTEMPTS:
                    raise urllib.error.URLError(
                        f"Judge HTTP transport failed: {type(error).__name__}"
                    ) from error
            except asyncio.CancelledError:
                row["error"] = "CancelledError"
                raise
            finally:
                row["elapsed_sec"] = round(time.monotonic() - started, 6)
            await asyncio.sleep(min(retry_delay, max(0, deadline - time.monotonic())))
