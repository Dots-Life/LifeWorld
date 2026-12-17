"""Host-only client of the single authoritative World native-time owner."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import time
from threading import Lock
from urllib.parse import urlsplit

FIELDS = {
    "run_id",
    "epoch_ns",
    "relative_ns",
    "request_sequence",
    "resolution_ns",
    "next_event_ns",
}
SETTLE_RECONNECT_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0)


class WorldPort:
    def __init__(self, base_url, headers, *, run_id, timeout_sec=180):
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers)
        self.run_id = run_id
        self.timeout_sec = timeout_sec  # Host time, never guest CLOCK_MONOTONIC.
        self.state = None
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("private World owner requires an explicit HTTP origin")
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._path = parts.path
        # One kept-alive connection for World event boundaries and admitted
        # consumers. Ordinary native timers need no remote settlement. Ambient
        # proxy settings are never consulted for World control
        # credentials, and no redirect may move the private owner.
        self._connection = None
        self._lock = Lock()

    def _open(self):
        kind = (
            http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        )
        return kind(self._host, self._port, timeout=self.timeout_sec)

    def _discard(self):
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def _exchange(self, operation, body):
        """Send one request on the kept-alive connection, in a worker thread."""
        with self._lock:
            retries = 0
            while True:
                reused = self._connection is not None
                if not reused:
                    self._connection = self._open()
                try:
                    self._connection.request(
                        "POST",
                        self._path + "/" + operation,
                        body=body,
                        headers={**self.headers, "Content-Type": "application/json"},
                    )
                    response = self._connection.getresponse()
                    payload = response.read()
                except (OSError, http.client.HTTPException) as error:
                    self._discard()
                    # A committed settlement is replayable by run + sequence,
                    # including a lost response on a fresh connection. Keep
                    # the exact body and authoritative bounds while reconnecting.
                    # bind has no settlement sequence: never retry that request.
                    if operation == "settle" and retries < len(SETTLE_RECONNECT_DELAYS):
                        delay = SETTLE_RECONNECT_DELAYS[retries]
                        retries += 1
                        logging.getLogger(__name__).warning(
                            "Native World settlement reconnect %d after %s",
                            retries,
                            type(error).__name__,
                        )
                        time.sleep(delay)
                        continue
                    raise
                # http.client never follows a redirect, so no handler is needed
                # to keep the private owner fixed; 3xx is simply not success.
                if response.status != 200:
                    self._discard()
                    proxy_error = response.getheader("x-lifeworld-proxy-error")
                    if (
                        operation == "settle"
                        and response.status == 502
                        and proxy_error == "upstream_transport_error"
                        and retries < len(SETTLE_RECONNECT_DELAYS)
                    ):
                        # Exactly the same retry contract as a direct lost TCP
                        # response: retain run, sequence and bounds. Never
                        # replay bind, application input, or unmarked owner 502s.
                        delay = SETTLE_RECONNECT_DELAYS[retries]
                        retries += 1
                        logging.getLogger(__name__).warning(
                            "Native World settlement reconnect %d after private proxy transport failure",
                            retries,
                        )
                        time.sleep(delay)
                        continue
                    ingress_error = response.getheader("x-lifeworld-ingress-error")
                    if ingress_error in {
                        "scope_connections_exhausted", "run_capacity_timeout", "scope_capacity_timeout",
                        "route_unavailable", "route_credential_invalid", "connection_grant_changed",
                    }:
                        raise RuntimeError(
                            "native World time ingress rejected request: " + ingress_error
                            + " (HTTP " + str(response.status) + ")"
                        )
                    raise RuntimeError(
                        "native World owner rejected the request: HTTP "
                        + str(response.status)
                    )
                return json.loads(payload)

    async def _call(self, operation, payload):
        body = json.dumps({"run_id": self.run_id, **payload}).encode()
        result = await asyncio.to_thread(self._exchange, operation, body)
        if (
            type(result) is not dict
            or set(result) != FIELDS
            or result["run_id"] != self.run_id
        ):
            raise RuntimeError("native World owner returned an incompatible state")
        for name in ("epoch_ns", "relative_ns", "request_sequence", "resolution_ns"):
            if type(result[name]) is not int or result[name] < 0:
                raise RuntimeError("native World owner returned an invalid time field")
        if result["resolution_ns"] < 1 or (
            result["next_event_ns"] is not None
            and (
                type(result["next_event_ns"]) is not int or result["next_event_ns"] < 0
            )
        ):
            raise RuntimeError("native World event boundary is invalid")
        if self.state is not None:
            for name in ("epoch_ns", "resolution_ns"):
                if result[name] != self.state[name]:
                    raise RuntimeError("native World clock identity changed")
            if (
                result["relative_ns"] < self.state["relative_ns"]
                or result["request_sequence"] < self.state["request_sequence"]
            ):
                raise RuntimeError("native World owner moved backwards")
        self.state = result
        return result

    def close(self):
        with self._lock:
            self._discard()

    async def bind(self):
        result = await self._call("bind", {})
        if result["relative_ns"] or result["request_sequence"]:
            raise RuntimeError(
                "a new guest cannot resume World time without its matching OS checkpoint"
            )
        return result

    async def next_event(self):
        if self.state is None:
            raise RuntimeError("native World is not bound")
        # The last settled event queue bounds local native timer grants. Every
        # World consumer enters through Calendar.operation(fresh_world=True),
        # and its return invalidates this cache before further native progress.
        # Actor inference is drained inside settlement. Thus ordinary native
        # timers can run without re-reading an unchanged World event queue.
        # settle() still rechecks under the lifecycle lock and may return an
        # earlier cut; that upper bound is never exposed before commitment.
        return self.state["next_event_ns"]

    async def settle(self, upper_ns, minimum_ns):
        if self.state is None:
            raise RuntimeError("native World is not bound")
        sequence = self.state["request_sequence"] + 1
        result = await self._call(
            "settle",
            {
                "request_sequence": sequence,
                "minimum_ns": minimum_ns,
                "relative_ns": upper_ns,
            },
        )
        if (
            result["request_sequence"] != sequence
            or not minimum_ns <= result["relative_ns"] <= upper_ns
        ):
            raise RuntimeError("native World settled outside the admitted bounds")
        return result["relative_ns"]
