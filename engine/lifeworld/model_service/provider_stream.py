"""Commit one model response before exposing any Agent or NPC tool arguments.

This is an inference-request boundary, not an Actor-turn replay mechanism.
Prior tool receipts remain in the exact input. Only an undelivered, incomplete
provider response can be discarded and retried. Buffering before publication
makes the same safety rule apply to Agent and Actor streams.
"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import tempfile
import time
from uuid import uuid4

import httpx

from .stream_protocol import StreamEvents
from .io import finish_io


_spool_worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="model-response")


async def _spool_io(operation, *args):
    # Closing an owned spool while an uncancelled worker still writes to it is
    # a resource race. Join admitted IO before propagating cancellation.
    return await finish_io(_spool_worker.submit(operation, *args))


class ProviderStreamError(ValueError):
    def __init__(self, category, *, retryable=False):
        super().__init__(category)
        self.category, self.retryable = category, retryable


class AnthropicMessage:
    """A native message must close every block and carry its actual stop event."""

    def __init__(self):
        self.decoder = StreamEvents()
        self.started = self.terminal = self.stopped = False
        self.blocks = set()
        self.used = set()

    def feed(self, chunk):
        try:
            events = self.decoder.feed(self.decoder.decode(chunk))
        except (UnicodeError, ValueError) as error:
            raise ProviderStreamError("invalid_provider_stream_frame") from error
        for event in events:
            kind = event.get("type")
            if kind == "ping":
                continue
            if self.terminal:
                raise ProviderStreamError("invalid_provider_message_order")
            if kind == "error":
                error = event.get("error") or {}
                raise ProviderStreamError(
                    "upstream_stream_error",
                    retryable=error.get("type") in {"overloaded_error", "api_error"},
                )
            if kind == "message_start":
                if self.started:
                    raise ProviderStreamError("invalid_provider_message_order")
                self.started = True
            elif not self.started:
                raise ProviderStreamError("invalid_provider_message_order")
            elif kind == "content_block_start":
                index = event.get("index")
                if type(index) is not int or index < 0 or index in self.used:
                    raise ProviderStreamError("invalid_provider_message_order")
                self.blocks.add(index)
                self.used.add(index)
            elif kind in {"content_block_delta", "content_block_stop"}:
                index = event.get("index")
                if index not in self.blocks:
                    raise ProviderStreamError("invalid_provider_message_order")
                if kind == "content_block_stop":
                    self.blocks.remove(index)
            elif kind == "message_delta":
                self.stopped = self.stopped or bool(
                    (event.get("delta") or {}).get("stop_reason")
                )
            elif kind == "message_stop":
                if self.blocks or not self.stopped:
                    raise ProviderStreamError("invalid_provider_message_order")
                self.terminal = True
        if self.decoder.invalid or self.decoder.done:
            raise ProviderStreamError("invalid_provider_stream_frame")

    def finish(self):
        try:
            self.decoder.finish()
        except ValueError as error:
            if not self.terminal and not self.decoder.invalid:
                # EOF can split a JSON frame or even a UTF-8 character. No
                # bytes have been published, so this is the same safe retry
                # boundary as a clean EOF between two incomplete events.
                raise ProviderStreamError(
                    "upstream_premature_eof", retryable=True
                ) from error
            raise ProviderStreamError("invalid_provider_stream_frame") from error
        if not self.terminal:
            raise ProviderStreamError("upstream_premature_eof", retryable=True)


@dataclass(frozen=True)
class ResponsePolicy:
    attempts: int = 3
    timeout_sec: float = 600
    max_bytes: int = 64 * 1024 * 1024
    memory_bytes: int = 256 * 1024
    retry_delay_sec: float = 0.25

    def __post_init__(self):
        if not (
            1 <= self.attempts <= 3
            and 0 < self.timeout_sec <= 600
            and 0 < self.memory_bytes <= self.max_bytes <= 64 * 1024 * 1024
            and 0 <= self.retry_delay_sec <= 5
        ):
            raise ValueError("invalid participant response admission bounds")


class AdmittedStream(httpx.AsyncByteStream):
    def __init__(self, spool):
        self.spool = spool

    async def __aiter__(self):
        try:
            while chunk := await _spool_io(self.spool.read, 64 * 1024):
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self):
        self.spool.close()


class ParticipantResponseGate:
    def __init__(self, record, *, policy=None):
        self.record = record
        self.policy = policy or ResponsePolicy()

    async def send(self, transport, request, *, identity, call_id):
        """No success headers or model bytes leave this function before commit."""
        request_digest = hashlib.sha256(request.content).hexdigest()

        async def event(kind, **data):
            await self.record(identity, kind, litellm_call_id=call_id, **data)

        try:
            async with asyncio.timeout(self.policy.timeout_sec):
                for number in range(1, self.policy.attempts + 1):
                    attempt_id = str(uuid4())
                    await event(
                        "provider_response_start",
                        attempt_id=attempt_id,
                        attempt=number,
                        request_sha256=request_digest,
                        request_bytes=len(request.content),
                        endpoint=request.url.path,
                        origin={
                            "scheme": request.url.scheme,
                            "host": request.url.host,
                            "port": request.url.port,
                        },
                        admission="message_commit",
                    )
                    response = None
                    spool = tempfile.SpooledTemporaryFile(
                        max_size=self.policy.memory_bytes
                    )
                    protocol = AnthropicMessage()
                    received = 0
                    digest = hashlib.sha256()
                    failure = None
                    committed = False
                    evidence_committed = False
                    started = time.monotonic()
                    try:
                        response = await transport.handle_async_request(request)
                        await event(
                            "provider_response_headers",
                            attempt_id=attempt_id,
                            status_code=response.status_code,
                            headers={
                                name: response.headers[name]
                                for name in (
                                    "content-type",
                                    "request-id",
                                    "x-request-id",
                                    "date",
                                    "cf-ray",
                                )
                                if name in response.headers
                            },
                        )
                        if not 200 <= response.status_code < 300:
                            # Ordinary HTTP errors retain their original body/status.
                            # SDK HTTP retry policy remains owned by that SDK.
                            committed = True
                            return response
                        if not response.headers.get("content-type", "").startswith(
                            "text/event-stream"
                        ):
                            raise ProviderStreamError(
                                "invalid_provider_stream_content_type"
                            )
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            received += len(chunk)
                            if received > self.policy.max_bytes:
                                raise ProviderStreamError(
                                    "provider_response_limit_exceeded"
                                )
                            digest.update(chunk)
                            await event(
                                "provider_response_bytes",
                                attempt_id=attempt_id,
                                encoding="base64",
                                data=base64.b64encode(chunk).decode("ascii"),
                                measurement="decoded_http_entity_before_adapter",
                            )
                            protocol.feed(chunk)
                            await _spool_io(spool.write, chunk)
                        protocol.finish()
                        await _spool_io(spool.seek, 0)
                        # aiter_bytes already decoded HTTP content encoding.
                        headers = [
                            (key, value)
                            for key, value in response.headers.raw
                            if key.lower()
                            not in {
                                b"content-encoding",
                                b"content-length",
                                b"transfer-encoding",
                            }
                        ]
                        result = httpx.Response(
                            response.status_code,
                            headers=headers,
                            stream=AdmittedStream(spool),
                            request=request,
                        )
                        committed = True
                        return result
                    except (httpx.TransportError, ProviderStreamError) as error:
                        failure = {
                            "type": type(error).__name__,
                            "category": getattr(
                                error, "category", "upstream_transport_failed"
                            ),
                            "retryable": getattr(
                                error,
                                "retryable",
                                isinstance(error, httpx.TransportError),
                            ),
                        }
                        if not failure["retryable"] or number == self.policy.attempts:
                            return self.rejection(request, failure["category"])
                    except BaseException as error:
                        failure = {
                            "type": type(error).__name__,
                            "category": "client_cancelled"
                            if isinstance(error, asyncio.CancelledError)
                            else "provider_admission_failed",
                            "retryable": False,
                        }
                        raise
                    finally:
                        try:
                            await event(
                                "provider_response_closed",
                                attempt_id=attempt_id,
                                delivery="admitted" if committed else "rejected",
                                terminal=protocol.terminal,
                                bytes_received=received,
                                sha256=digest.hexdigest(),
                                error=failure,
                                elapsed_sec=time.monotonic() - started,
                            )
                            evidence_committed = True
                        finally:
                            try:
                                if response is not None and (
                                    not committed
                                    or protocol.terminal
                                    or not evidence_committed
                                ):
                                    await response.aclose()
                            except BaseException:
                                spool.close()
                                raise
                            finally:
                                if (
                                    not committed
                                    or not protocol.terminal
                                    or not evidence_committed
                                ):
                                    spool.close()
                    await asyncio.sleep(self.policy.retry_delay_sec * number)
        except TimeoutError:
            await event(
                "provider_response_timeout",
                error={"category": "provider_response_deadline"},
            )
            return self.rejection(request, "provider_response_deadline")

    @staticmethod
    def rejection(request, category):
        return httpx.Response(
            502,
            request=request,
            json={
                "type": "error",
                "error": {"type": "api_error", "message": category},
            },
        )
