"""The cua-computer-server wire protocol, as an async client.

cua-server is an HTTP RPC surface exposed by a desktop VM. It can be the only
available channel into a machine Harbor did not create: one endpoint that runs
shell commands and moves bytes.

Two endpoints matter:

  ``GET  /status``   liveness. ``{"status": "ok"}`` when the server is up.
  ``POST /cmd``      everything else, as ``{"command": ..., "params": {...}}``.

The reply to ``/cmd`` is **server-sent events**, and the first ``data:`` line
carries the whole result; later events are progress/keepalive that no caller
here consumes. So every call reads until the first complete ``data:`` line and
stops.

That line can be multiple megabytes (a ``read_bytes`` chunk arrives base64'd
inside it), which is why the reader below scans a ``bytearray`` incrementally
instead of using an iterate-by-line helper: line iterators rebuild a growing
pending buffer on every small chunk, making a single multi-MB line O(n^2).
The scan cursor keeps that work linear without buffering an already complete
small event until another chunk arrives or the server closes the stream.

This module knows nothing about Harbor environments or benchmark tasks; it is
only the transport they build on.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

# Transport-only retries. They are enabled only when the caller knows the RPC
# is idempotent: a read timeout cannot tell us whether a remote shell command
# already ran, so replaying arbitrary run_command requests is unsafe.
_MAX_TRANSPORT_RETRIES = 3
_TRANSPORT_RETRY_DELAY_SEC = 2.0


class CuaTransportError(RuntimeError):
    """The request never produced a usable reply (connect, read, or parse)."""


class CuaCommandError(RuntimeError):
    """cua-server answered, and the answer was ``success: false``."""


@dataclass
class CuaCommandResult:
    """What ``run_command`` came back with.

    ``return_code`` is the remote process's exit status. A transport failure
    does not land here -- it raises :class:`CuaTransportError` -- so a result
    object always describes a command that actually ran.
    """

    stdout: str
    stderr: str
    return_code: int


def _first_sse_payload(
    buffer: bytearray, start: int, scan_from: int
) -> tuple[dict | None, int, int]:
    """Scan ``buffer`` for the first complete ``data:`` line and parse its JSON.

    Returns ``(payload_or_None, next_line_start, next_scan_position)``. The two
    positions are threaded back in by the caller so no byte is ever rescanned:
    that is what keeps the scan linear over a multi-MB line.
    """
    while True:
        newline = buffer.find(b"\n", scan_from)
        if newline == -1:
            return None, start, len(buffer)
        line = bytes(buffer[start:newline]).rstrip(b"\r")
        start = scan_from = newline + 1
        if line.startswith(b"data:"):
            return _parse_data_line(line), start, scan_from


def _parse_data_line(line: bytes) -> dict | None:
    raw = line[len(b"data:") :].strip()
    # A UTF-8 BOM ahead of the JSON has been seen from the Windows build of
    # cua-server; json.loads rejects it.
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class CuaClient:
    """An async client bound to one cua-server base URL.

    Holds a single ``httpx.AsyncClient`` for its lifetime, so the connection to
    a long-lived VM is reused across the thousands of calls a trial makes.
    Callers must ``aclose()`` it (the environment does this in ``stop()``).
    """

    def __init__(
        self,
        base_url: str,
        *,
        connect_timeout_sec: float = 15.0,
        logger: logging.Logger | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._connect_timeout_sec = connect_timeout_sec
        self._logger = logger or logging.getLogger(__name__)
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()

    @property
    def cmd_url(self) -> str:
        return f"{self.base_url}/cmd"

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            async with self._client_lock:
                if self._client is None:
                    self._client = httpx.AsyncClient(
                        headers={"Content-Type": "application/json"},
                        # Per-request timeouts override this; the connect bound
                        # is what stops a dead box from hanging a whole trial.
                        timeout=httpx.Timeout(
                            self._connect_timeout_sec,
                            connect=self._connect_timeout_sec,
                        ),
                    )
        return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    # ----------------------------------------------------------------- health

    async def status(self, *, timeout_sec: float = 10.0) -> dict | None:
        """``GET /status``, or None if it did not answer healthily.

        Returns rather than raises: every caller of this is a poll loop that
        treats "not yet" and "not reachable" the same way.
        """
        try:
            client = await self._http()
            response = await client.get(f"{self.base_url}/status", timeout=timeout_sec)
            if response.status_code != 200:
                return None
            body = response.json()
        except Exception as e:  # noqa: BLE001 - any miss is "not ready"
            self._logger.debug("cua /status on %s: %s", self.base_url, e)
            return None
        if not isinstance(body, dict) or body.get("status") != "ok":
            return None
        return body

    # ------------------------------------------------------------------- rpc

    async def command(
        self,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_sec: float,
        retry_transport: bool = True,
    ) -> dict:
        """One ``/cmd`` round trip, returning the first SSE event's JSON.

        When ``retry_transport`` is true, retries transport failures only.
        ``success: false`` is a real answer and comes back to the caller
        untouched -- deciding whether a failed command is fatal belongs to
        whoever asked for it.
        """
        body = {"command": command, "params": params or {}}
        last_error = "no response"

        max_attempts = _MAX_TRANSPORT_RETRIES if retry_transport else 1
        for attempt in range(1, max_attempts + 1):
            try:
                return await self._post_once(body, timeout_sec=timeout_sec)
            except CuaTransportError as e:
                last_error = str(e)
                if attempt < max_attempts:
                    self._logger.debug(
                        "cua %s on %s failed (attempt %d/%d): %s",
                        command,
                        self.base_url,
                        attempt,
                        max_attempts,
                        e,
                    )
                    await asyncio.sleep(_TRANSPORT_RETRY_DELAY_SEC * attempt)

        raise CuaTransportError(
            f"cua {command} on {self.base_url} failed after "
            f"{max_attempts} attempts: {last_error}"
        )

    async def _post_once(self, body: dict, *, timeout_sec: float) -> dict:
        client = await self._http()
        timeout = httpx.Timeout(timeout_sec, connect=self._connect_timeout_sec)
        try:
            async with client.stream(
                "POST", self.cmd_url, json=body, timeout=timeout
            ) as response:
                if response.status_code != 200:
                    raise CuaTransportError(f"HTTP {response.status_code}")
                payload = await self._read_first_event(response)
        except CuaTransportError:
            raise
        except Exception as e:  # httpx raises a wide family here
            raise CuaTransportError(f"{type(e).__name__}: {e}") from e

        if payload is None:
            raise CuaTransportError("stream closed before a parsable data: event")
        return payload

    @staticmethod
    async def _read_first_event(response: httpx.Response) -> dict | None:
        buffer = bytearray()
        start = scan_from = 0
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            buffer.extend(chunk)
            payload, start, scan_from = _first_sse_payload(buffer, start, scan_from)
            if payload is not None:
                return payload
        # Server closed right after the data line without a trailing newline.
        tail = bytes(buffer[start:]).rstrip(b"\r\n")
        return _parse_data_line(tail) if tail.startswith(b"data:") else None

    # -------------------------------------------------------------- commands

    async def run_command(
        self,
        command: str,
        *,
        timeout_sec: float,
        retry_transport: bool = False,
    ) -> CuaCommandResult:
        """Run a shell command and wait for it to finish.

        ``timeout_sec`` bounds the HTTP request, which holds open for the whole
        remote command -- so it is also the command's wall clock. A transport
        timeout is ambiguous: the command may already have run, so it is not
        replayed unless the caller explicitly marks it idempotent. For anything
        long-running, drive this through the environment's detach+poll path.
        """
        data = await self.command(
            "run_command",
            {"command": command},
            timeout_sec=timeout_sec,
            retry_transport=retry_transport,
        )
        if not data.get("success"):
            # cua-server refused to run it at all (bad request, server-side
            # error). That is distinct from a command that ran and exited
            # non-zero, which arrives with success: true.
            raise CuaCommandError(str(data.get("error") or "command failed"))
        return CuaCommandResult(
            stdout=data.get("stdout") or "",
            stderr=data.get("stderr") or "",
            return_code=int(data.get("return_code") or 0),
        )

    async def write_text(
        self, path: str, content: str, *, timeout_sec: float = 300.0
    ) -> None:
        data = await self.command(
            "write_text", {"path": path, "content": content}, timeout_sec=timeout_sec
        )
        if not data.get("success"):
            raise CuaCommandError(
                f"write_text({path}) failed: {data.get('error') or 'unknown error'}"
            )

    async def read_bytes(
        self, path: str, *, offset: int, length: int, timeout_sec: float = 300.0
    ) -> bytes:
        data = await self.command(
            "read_bytes",
            {"path": path, "offset": offset, "length": length},
            timeout_sec=timeout_sec,
        )
        if not data.get("success"):
            raise CuaCommandError(
                f"read_bytes({path}) failed: {data.get('error') or 'unknown error'}"
            )
        return base64.b64decode(data.get("content_b64") or "")
