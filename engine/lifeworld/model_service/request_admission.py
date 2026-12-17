"""Authenticated global admission; the complete HTTP response owns the lease."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import json

from fastapi import HTTPException

from .dump import state_root

request_leases = ContextVar("model_admission_leases", default=None)


async def admit_request(identity, request, *, estimated_tokens: int = 0):
    leases = request_leases.get()
    if leases is None:
        raise RuntimeError("model admission middleware is required")
    reader, writer = await asyncio.open_unix_connection(state_root() / "admission.sock")
    # Register before the first cancellable write. Middleware always releases
    # this connection, including authentication errors and empty/failed streams.
    leases.append(writer)
    payload = {k: identity[k] for k in ("model", "principal")}
    if isinstance(estimated_tokens, int) and estimated_tokens > 0:
        payload["estimated_tokens"] = estimated_tokens
    writer.write(json.dumps(payload).encode() + b"\n")
    await writer.drain()
    granted = asyncio.create_task(reader.readline())
    stopping = False

    async def disconnect():
        # Authentication has consumed the body. A queued request must retire
        # before LiteLLM's provider disconnect listener starts as well.
        while not stopping and not await request.is_disconnected():
            await asyncio.sleep(0.1)

    lost = asyncio.create_task(disconnect())
    try:
        done, _ = await asyncio.wait(
            (granted, lost), return_when=asyncio.FIRST_COMPLETED
        )
        if lost in done:
            raise HTTPException(499, "model client disconnected during admission")
        if json.loads(await granted) != {"status": "admitted"}:
            raise ValueError("invalid admission response")
    except (OSError, ValueError):
        raise HTTPException(503, "model admission service is unavailable") from None
    finally:
        # ASGI disconnect polling may suppress cancellation inside its own
        # CancelScope. Keep an explicit lifetime signal so a granted request
        # cannot be stranded forever while joining this observer.
        stopping = True
        granted.cancel()
        lost.cancel()
        await asyncio.gather(granted, lost, return_exceptions=True)


async def reconcile_request_tokens(actual_tokens: int) -> None:
    """Report actual billed tokens (prompt + cache_read + output) to active admission leases."""
    if not isinstance(actual_tokens, int) or actual_tokens < 0:
        return
    leases = request_leases.get()
    if not leases:
        return
    frame = json.dumps({"operation": "reconcile", "actual_tokens": actual_tokens}).encode() + b"\n"
    for writer in list(leases):
        if writer.is_closing():
            continue
        try:
            writer.write(frame)
            await writer.drain()
        except OSError:
            pass


class RequestAdmission:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        leases = []
        token = request_leases.set(leases)
        try:
            await self.app(scope, receive, send)
        finally:
            for lease in leases:
                lease.close()
            request_leases.reset(token)
