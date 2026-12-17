"""Application query subscriptions, with no polling or internal event exposure.

A website subscribes to the same declared queries and public fields it renders.
Only durable changes to application data cause reevaluation; an unchanged
projection emits nothing. Waiting sockets and slow consumers hold no World lock.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import select
import socket
from threading import RLock
from uuid import uuid4

from lifeworld.apps.platform import AppCommandError
from lifeworld.gui.static_client import HIDDEN_SCHEDULER_FIELDS, project_public_time
from lifeworld.server.service import ToolError

DATA_OWNERS = frozenset(
    {"systems", "apps", "documents", "personal_devices", "renderer_failures"}
)


def validate_views(protocol, value):
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        raise ValueError("Subscribe to between 1 and 64 page queries")
    operations = {row.name: row for row in protocol.manifest.interaction.operations}
    checked = []
    for view in value:
        if (
            type(view) is not dict
            or set(view) != {"operation", "inputs", "fields"}
            or type(view["operation"]) is not str
            or type(view["inputs"]) is not dict
            or not isinstance(view["fields"], list)
            or not view["fields"]
            or any(type(field) is not str for field in view["fields"])
        ):
            raise ValueError("Each page query requires operation, inputs and fields")
        operation = operations.get(view["operation"])
        allowed = set(operation.view_model) if operation is not None else set()
        if protocol.manifest.runtime.kind == "declarative":
            action = next(
                (
                    row
                    for row in protocol.manifest.actions
                    if row.name == view["operation"]
                ),
                None,
            )
            if action is not None and action.kind == "list":
                allowed.add(action.collection)
        allowed -= HIDDEN_SCHEDULER_FIELDS
        if (
            operation is None
            or operation.interaction_kind != "query"
            or not set(view["fields"]) <= allowed
            or len(set(view["fields"])) != len(view["fields"])
        ):
            raise ValueError("Page subscriptions require declared public query fields")
        checked.append(deepcopy(view))
    return tuple(checked)


class QuerySubscription:
    def __init__(self, hub, app_id, views, digest):
        self.hub, self.app_id, self.views = hub, app_id, views
        self.digest = digest
        self.reader, self.writer = socket.socketpair()
        self.reader.setblocking(False)
        self.writer.setblocking(False)
        self._lock = RLock()
        self._pending = None
        self.closed = False
        self.publish("change", {"revision": uuid4().hex})

    def publish(self, event, value):
        with self._lock:
            if self.closed:
                return
            wake = self._pending is None
            self._pending = (event, value)
            if wake:
                self.writer.send(b"1")

    def take(self):
        with self._lock:
            if self.closed or self._pending is None:
                return None
            self.reader.recv(1)
            pending, self._pending = self._pending, None
            return pending

    def close(self):
        with self.hub._lock:
            self.hub._subscriptions.discard(self)
        with self._lock:
            if not self.closed:
                self.closed = True
                self.writer.close()
                self.reader.close()

    def stream(self, handler):
        handler.close_connection = True
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Connection", "close")
        handler.end_headers()
        try:
            while not self.closed:
                pending = self.take()
                if pending is not None:
                    event, value = pending
                    handler._write_body(
                        (
                            "event: " + event + "\ndata: " + json.dumps(value) + "\n\n"
                        ).encode()
                    )
                    handler.wfile.flush()
                    if event == "service-error":
                        return
                # No World access, heartbeat, browser timer or socket timeout.
                # Readability of the client socket means EOF (or an invalid
                # pipelined request on this Connection: close response).
                try:
                    ready, _, _ = select.select(
                        [handler.connection, self.reader], [], []
                    )
                except (OSError, ValueError):
                    if self.closed:
                        return
                    raise
                if handler.connection in ready:
                    return
        finally:
            self.close()


class AppQueryChanges:
    def __init__(self, service):
        self.service = service
        self._lock = RLock()
        self._subscriptions = set()

    def app_ids(self):
        with self._lock:
            return {subscription.app_id for subscription in self._subscriptions}

    @staticmethod
    def affects_views(changed_owners):
        return bool(DATA_OWNERS.intersection(changed_owners))

    def _digest(self, app_id, views):
        projected = []
        for view in views:
            # The caller holds the lifecycle gate. Direct adapter reads avoid
            # recursively settling/saving while publishing the current cut.
            result = self.service.adapter.read_view(
                app_id, view["operation"], view["inputs"]
            )
            projected.append(
                project_public_time({key: result.get(key) for key in view["fields"]})
            )
        return hashlib.sha256(
            json.dumps(
                projected, sort_keys=True, ensure_ascii=False, allow_nan=False
            ).encode()
        ).digest()

    def subscribe(self, app_id, views):
        protocol = self.service.renderer_protocol(app_id)
        views = validate_views(protocol, views)
        try:
            digest = self._digest(app_id, views)
        except AppCommandError as error:
            raise ToolError(
                str(error), code=error.code, status=error.http_status
            ) from error
        subscription = QuerySubscription(self, app_id, views, digest)
        with self._lock:
            self._subscriptions.add(subscription)
        return subscription

    def prepare(self, changed_owners):
        """Read only active views after a real data change; publish after save."""
        if not self.affects_views(changed_owners):
            return []
        with self._lock:
            subscriptions = tuple(self._subscriptions)
        ready = []
        cache = {}
        for subscription in subscriptions:
            key = (subscription.app_id, json.dumps(subscription.views, sort_keys=True))
            try:
                if key not in cache:
                    cache[key] = self._digest(subscription.app_id, subscription.views)
                digest = cache[key]
            except Exception:
                # An obsolete/deleted view or a failed App must be visible to
                # its client. Never replace it with a silent empty projection.
                ready.append(
                    (
                        subscription,
                        "service-error",
                        {"error": "页面更新暂时不可用，请刷新后重试。"},
                    )
                )
                continue
            if digest != subscription.digest:
                subscription.digest = digest
                ready.append((subscription, "change", {"revision": uuid4().hex}))
        return ready

    @staticmethod
    def publish(ready):
        for subscription, event, value in ready:
            subscription.publish(event, value)

    def close(self):
        with self._lock:
            subscriptions = tuple(self._subscriptions)
        for subscription in subscriptions:
            subscription.close()
