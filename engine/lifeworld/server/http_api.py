"""Separate public products and the trusted World control plane.

The public listener exposes ordinary application interfaces. Native time,
Actor input, persistence, verifier records and diagnostics use the private
listener, which deployment network policy must keep outside the Agent guest.
Formal Worlds begin frozen and are driven by one bound native clock owner.
"""

from __future__ import annotations

from lifeworld.core.native_time import NativeTimeError, NativeWorldTime

import json
import html as html_lib
import os
import sys
from contextlib import ExitStack, contextmanager
from tempfile import SpooledTemporaryFile
import threading
import traceback
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from lifeworld.actors.dialogue import DialogueRequestError
from lifeworld.actors.messages import UserMessageError
from lifeworld.actors.model import ActorModelError
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.clock import MODE_FROZEN
from lifeworld.core.runtime_coordinator import (
    LifecycleCancelled,
    WorldRuntimeCoordinator,
)
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.core.storage import (
    append_json_lines,
    load_json_lines,
)
from lifeworld.gui.renderer import _env as _gui_env, get_renderer
from lifeworld.gui.declarative_renderer import DeclarativePackageRenderer
from lifeworld.gui.surface import ActionOutcome
from lifeworld.server.service import ToolError, WorldMCPService
from lifeworld.task_package import load_task_runtime
from lifeworld.task_package.compiler import ResolvedTaskPackage
from lifeworld.task_package.world_builder import build_environment_world
from lifeworld.task_package.workspace import load_workspace_runtime
from lifeworld.verifier.truth_catalog import current_verifier_truth_catalog
from lifeworld.verifier.truth_projection import project_world_truths

# App command slug → app_id (matches CLI shim names).
APP_MAP = {
    "lxq": "travel",
    "andun": "insurance",
    "kangyo": "medical",
    "dxbank": "bank",
    "youxuan": "shop",
    "xiaoji": "ugc",
    "xunlu": "maps",
    "qiantong": "visa",
    "shimin": "gov",
    "zaojia": "reno",
    "wdgj": "docs",
    "jida": "taxi",
    "youxiang": "food",
    "buyi": "fabric",
    "yungong": "factory",
    "guangying": "studio",
    "qingzhi": "weather",
    "hexian": "grocery",
    "jiaxiu": "home_service",
    "xuzao": "supplydesk",
}
APP_DESCS = {
    "lxq": "旅途星球 — 酒店/机票/景点",
    "andun": "安盾 — 保险/投保/理赔",
    "kangyo": "康佑 — 医疗/挂号/缴费",
    "dxbank": "鼎信银行 — 余额/交易",
    "youxuan": "优选 — 电商/比价",
    "xiaoji": "小记 — 笔记/攻略",
    "xunlu": "寻路 — 地图/路线",
    "qiantong": "签通 — 签证/预约",
    "shimin": "市民通 — 政务/医保",
    "zaojia": "造家 — 装修/施工",
    "wdgj": "文档管家 — 文件/归档",
    "jida": "即达 — 打车",
    "youxiang": "悠享 — 外卖",
    "buyi": "布易 — 面料/寄样",
    "yungong": "云工厂 — 询价/打版",
    "guangying": "光影 — 模特/摄影/场地",
    "qingzhi": "晴知 — 本地天气",
    "hexian": "禾鲜 — 生鲜到家",
    "jiaxiu": "居安修 — 家庭上门服务",
    "xuzao": "序造 — 生产协同与供应进度",
}


# =============================================================================
# Shared state
# =============================================================================


class EngineState:
    """Singleton holding the loaded world, service, and event engine."""

    def __init__(self):
        self._durable_state = None
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _grant_browser_session(self, app_id):
        from lifeworld.gui import site_protection

        grant = getattr(site_protection, "grant_browser_session", None)
        if grant is None:
            return {"app_id": app_id, "granted": False, "reason": "unavailable"}
        return grant(self, app_id)

    def _initialize(self):
        task_package_path = os.environ.get("LIFEWORLD_TASK_PACKAGE", "").strip()
        workspace_path = os.environ.get("LIFEWORLD_WORKSPACE_SPEC", "").strip()
        state_path = os.environ.get("LIFEWORLD_STATE", "/engine-state/world-state")
        self.notif_dir = os.environ.get("LIFEWORLD_NOTIF_DIR", "/shared/notifications")

        if "LIFEWORLD_TIME_RATE" in os.environ:
            raise RuntimeError(
                "LIFEWORLD_TIME_RATE is retired; bind the native clock owner"
            )
        if bool(task_package_path) == bool(workspace_path):
            raise RuntimeError(
                "Exactly one of LIFEWORLD_TASK_PACKAGE or LIFEWORLD_WORKSPACE_SPEC "
                "is required; evaluation and personal environments have distinct inputs"
            )
        self.environment_package = (
            load_task_runtime(task_package_path)
            if task_package_path
            else load_workspace_runtime(workspace_path)
        )
        self.task_package = (
            self.environment_package
            if isinstance(self.environment_package, ResolvedTaskPackage)
            else None
        )
        self.launch_kind = (
            "evaluation" if self.task_package is not None else "experience"
        )
        persona = self.environment_package.persona
        self.preview_enabled = os.environ.get("LIFEWORLD_PREVIEW_PAUSED", "0") == "1"
        self.state_path = Path(state_path)
        self.documents = ScopedDocumentStore(self.state_path.parent / "documents")
        saved = None
        if self.state_path.exists():
            self._durable_state, saved = WorldStateStore.open(self.state_path)
        self.world = build_environment_world(
            self.environment_package,
            mode=MODE_FROZEN,
            document_store=self.documents,
            restored_state=(
                {
                    key: value
                    for key, value in saved.items()
                    if key != "development_preview"
                }
                if saved is not None
                else None
            ),
            diagnostics_dir=self.state_path.parent / "incidents",
        )
        self.world.actor_runtime.bind_trajectory_journal(
            self.state_path.parent / "actor-trajectory.jsonl"
        )
        # I-18 C: user-delegated sign-in reaches the browser session store only
        # through the single session API owned by the website protection layer
        # (I-19 ``grant_browser_session``), resolved at call time.
        self.world.ctx.grant_browser_session = self._grant_browser_session

        if saved is not None:
            if self.preview_enabled:
                preview = saved.get("development_preview")
                if not isinstance(preview, dict) or not isinstance(
                    preview.get("paused"), bool
                ):
                    raise RuntimeError(
                        "development preview snapshot is missing its paused state"
                    )
                if not preview["paused"] and self.world.native_clock is None:
                    self.world.clock.resume_wall()
        self.coordinator = WorldRuntimeCoordinator(self.world)

        self.persona_id = persona.persona_id
        self.app_domains: dict[str, str] = {}
        for app in self.world.apps.values():
            app.set_user(self.persona_id)
            package = app._package_manifest
            self.app_domains[app.app_id] = str(package.domain).lower().rstrip(".")
        self.domain_apps = {
            domain: app_id for app_id, domain in self.app_domains.items()
        }
        self.app_interfaces = self.environment_package.app_interfaces()
        from lifeworld.gui.client_sessions import ClientSessions

        self.client_sessions = ClientSessions()
        self.allow_loopback_gui = os.environ.get(
            "LIFEWORLD_ALLOW_LOOPBACK_GUI", ""
        ).lower() in {"1", "true", "yes"}

        self.svc = WorldMCPService(self.world, coordinator=self.coordinator)
        from lifeworld.gui.client_changes import AppQueryChanges

        self.client_changes = AppQueryChanges(self.svc)
        # Server-side task interactions are a separate append-only journal.
        # The agent never sees this; /calllog publishes the in-memory projection.
        self._call_log_path = self.state_path.parent / "engine_calls.jsonl"
        self._call_log_lock = threading.Lock()
        self.call_log = self._load_call_log()
        self._last_saved_actor_revision = -1
        self._save()
        print(
            f"[engine] ready: user={self.persona_id} apps={len(self.world.apps)} "
            f"tools={len(self.svc.tool_names())} clock=native "
            f"processes={len(self.world.get_system('simulation').specs)} at={self.world.clock.iso()}",
            file=sys.stderr,
            flush=True,
        )

    def _get_renderer(self, app_id: str):
        if "gui" not in self.app_interfaces.get(app_id, ()):
            return None
        """Get or create a renderer instance for the given app_id."""
        if not hasattr(self, "_renderers"):
            self._renderers = {}
        if app_id not in self._renderers:
            app = self.world.apps.get(app_id)
            package = getattr(app, "_package_manifest", None)
            if package is None:
                return None
            cls = get_renderer(app_id, package)
            if cls is not None:
                self._renderers[app_id] = cls(self.world, self.svc)
            else:
                app = self.world.apps.get(app_id)
                package = getattr(app, "_package_manifest", None)
                if package is None or package.runtime.kind != "declarative":
                    return None
                self._renderers[app_id] = DeclarativePackageRenderer(
                    self.world, self.svc, package
                )
        return self._renderers[app_id]

    def close(self) -> None:
        if hasattr(self, "client_changes"):
            self.client_changes.close()
        if self._durable_state is not None:
            self._durable_state.close()

    def persisted_snapshot(self) -> dict[str, Any]:
        self.world.kernel.ensure_healthy()
        try:
            # Native fast-forward keeps clock-only cuts in memory.  Terminal
            # export is the explicit durable boundary, so publish the current
            # instant once before returning the recovered snapshot.
            if self.world.native_clock is not None and (
                self._durable_state.needs_clock_save(self.world)
                or self._durable_state.needs_semantic_save(self.world)
            ):
                self._save()
            return self._durable_state.snapshot()
        except Exception as error:
            self.world.kernel.mark_fault(
                "persistence_failure", "world_state_export", exc=error
            )
            raise

    def typed_truth_projection(self) -> dict[str, Any]:
        """Project exactly the registered truths this Task's verifier selected.

        The Verifier scores from this, not from the World snapshot: it contains
        typed values with owner, provenance, and an evidence cut, and nothing a
        task did not declare. Selecting an unregistered reference fails here
        rather than silently producing an unscoreable trial.

        The selection is read from `verifier_truth_refs`, which every projection
        publishes. An Engine Bundle deliberately carries no evaluation -- the
        engine must not hold the rubric it is being scored against -- so reading
        the rubric here worked only for an authoring checkout and faulted every
        trial that ran the compiled bundle, which is how the operator console
        runs.
        """
        if self.task_package is None:
            raise ValueError("personal workspaces do not have a verifier contract")
        catalog_order = tuple(
            row.truth_ref for row in current_verifier_truth_catalog().truths
        )
        selected = set(self.task_package.verifier_truth_refs)
        return project_world_truths(
            self.world,
            actor_ref=self.persona_id,
            task_id=self.task_package.task_id,
            truth_refs=tuple(row for row in catalog_order if row in selected),
        )

    def _save(self, *, skip_clock_only: bool = False) -> None:
        """Publish the current complete World cut when an owner changed.

        Native time advances update the clock owner on every admitted cut.  A
        cut which changed only ``world_sec``/``native_clock`` cannot be used to
        resume a guest anyway (the guest requires its matching OS checkpoint),
        and writing the complete owner tree for it dominates fast-forward
        cost.  Keep those clock-only updates in memory until a business/Actor
        owner changes or an explicit terminal settle requests a durable cut.
        """
        self.world.kernel.ensure_healthy()
        durable_state = self._durable_state
        if skip_clock_only and durable_state is not None:
            if not durable_state.needs_semantic_save(self.world):
                return
        with self.coordinator.lifecycle("persist"):
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            if self._durable_state is None:
                snapshot = self.world.snapshot()
                if self.preview_enabled:
                    snapshot["development_preview"] = {"paused": self.preview_paused}
                try:
                    self._durable_state = WorldStateStore.create(
                        self.state_path, snapshot
                    )
                except Exception as error:
                    self.world.kernel.mark_fault(
                        "persistence_failure", "world_state_create", exc=error
                    )
                    raise
                changed_owners = frozenset(snapshot)
            else:
                changed_owners = self._durable_state.save(
                    self.world,
                    preview_paused=self.preview_paused
                    if self.preview_enabled
                    else None,
                )
            if hasattr(self, "client_changes") and self.client_changes.affects_views(
                changed_owners
            ):
                # Query projections may refresh App-owned materialized views.
                # Persist any such local changes before notifying the client;
                # projection evaluation itself never recursively publishes.
                before_apps = {
                    app_id: self.world.apps[app_id]._snapshot_runtime()
                    for app_id in self.client_changes.app_ids()
                }
                ready = self.client_changes.prepare(changed_owners)
                if any(
                    self.world.apps[app_id]._snapshot_runtime() != before
                    for app_id, before in before_apps.items()
                ) or self._durable_state.needs_component_save(self.world):
                    self._durable_state.save(
                        self.world,
                        preview_paused=self.preview_paused
                        if self.preview_enabled
                        else None,
                    )
                self.client_changes.publish(ready)
            self._last_saved_actor_revision = self._durable_state.saved_actor_revision
            from .notification_files import export_notifications

            export_notifications(
                self.world.get_system("communication"), self.notif_dir, self.persona_id
            )

    def _save_native_ingress_cut(self) -> bool:
        """Publish the current native clock without waiting for World work.

        Trajectory ingress deliberately stays off the business lock while an
        Actor call is running.  When the lock is free, this opportunistically
        closes the pending clock-only cut so observations from the completed
        native wait are accepted.  A busy lock leaves the last fsynced cut as
        the validation boundary and returns immediately.
        """
        if not self.coordinator._lock.acquire(blocking=False):
            return False
        try:
            if (
                self.world.native_clock is not None
                and self._durable_state.needs_clock_save(self.world)
            ):
                self._save()
            return True
        finally:
            self.coordinator._lock.release()

    def _load_call_log(self) -> list[dict[str, Any]]:
        try:
            rows = load_json_lines(self._call_log_path)
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        for index, row in enumerate(rows, start=1):
            if (
                set(row) != {"at_unix", "world_time", "what"}
                or not isinstance(row["at_unix"], (int, float))
                or isinstance(row["at_unix"], bool)
                or not isinstance(row["world_time"], str)
                or not row["world_time"]
                or not isinstance(row["what"], str)
                or not row["what"]
            ):
                raise RuntimeError(f"invalid Engine call-log row {index}")
        return rows

    def _note_call(self, what: str) -> None:
        """Durably append one task interaction in O(1) storage work."""
        import time as _time

        row = {
            "at_unix": _time.time(),
            "world_time": self.world.clock.iso(),
            "what": str(what),
        }
        with self._call_log_lock:
            append_json_lines([row], self._call_log_path)
            self.call_log.append(row)

    @property
    def preview_paused(self) -> bool:
        return (
            self.preview_enabled
            and self.world.native_clock is None
            and self.world.clock.mode == MODE_FROZEN
        )

    def resume_preview(self) -> dict[str, Any]:
        if not self.preview_enabled:
            raise ValueError("this world is not a development preview")
        if self.preview_paused:
            self.world.clock.resume_wall()
            self._save()
        return {
            "ok": True,
            "paused": False,
            "world_time": self.world.clock.iso(),
            "world_sec": self.world.clock.seconds(),
        }

    def sync(self) -> None:
        resolved = self.coordinator.sync()
        if (
            resolved
            or self.world.kernel.event_store.position != self._durable_state.cursor
            or self.world.actor_runtime.persistence_revision
            != self._last_saved_actor_revision
        ):
            self._save()

    def is_public_tool(self, tool: str) -> bool:
        """Only @tool-decorated app methods are callable from the public API."""
        parts = tool.split(".", 1)
        if len(parts) != 2:
            return False
        _app_id, method = parts
        if method.startswith("_"):
            return False
        return tool in self.svc._tools


_state: EngineState | None = None


def _get_state() -> EngineState:
    global _state
    if _state is None:
        _state = EngineState()
    return _state


# =============================================================================
# Sanitized error helper
# =============================================================================


def _safe_error(e: Exception) -> str:
    """User-facing error message with no internal details."""
    msg = str(e)
    # Strip anything that looks like an internal path or module name.
    for leak in (
        "lifeworld",
        "LifeWorld",
        "/engine/",
        "Traceback",
        'File "',
        "line ",
        "world_engine",
        "http_api",
    ):
        if leak in msg:
            return "操作失败，请检查参数后重试。"
    return msg


def _record_incident(error: Exception, *, surface: str) -> str:
    """Log complete diagnostics privately and return an opaque support id."""
    incident_id = uuid.uuid4().hex[:12]
    print(
        json.dumps(
            {
                "event": "lifeworld_programmer_fault",
                "incident_id": incident_id,
                "surface": surface,
                "error_type": type(error).__name__,
                "error": str(error),
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
        flush=True,
    )
    traceback.print_exception(error, file=sys.stderr)
    return incident_id


def _incident_message(incident_id: str) -> str:
    return f"服务暂时不可用，请稍后重试（参考号：{incident_id}）"


# =============================================================================
# Public App API handler — :8080
# =============================================================================


class ClientDisconnected(ConnectionError):
    """The peer closed while writing a response; business work may be committed."""


class ResponseTransport(BaseHTTPRequestHandler):
    def handle_one_request(self):
        # Keep the standard library's parser, dispatch and connection handling.
        # parse_request enters a transaction only after all request bytes are
        # available; its exit renders a stable response before network writes.
        with ExitStack() as scope:
            self._request_scope = scope
            super().handle_one_request()

    def parse_request(self):
        if not super().parse_request():
            return False
        if not self.server.coordinate_requests:
            return True
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if (
                len(lengths) > 1
                or (lengths and not lengths[0].strip().isascii())
                or (lengths and not lengths[0].strip().isdigit())
                or self.headers.get("Transfer-Encoding") is not None
            ):
                raise ValueError("unsupported request framing")
            length = int(lengths[0]) if lengths else 0
        except ValueError:
            self.send_error(
                400, "A single Content-Length is required for request bodies"
            )
            self.close_connection = True
            return False
        if self.command == "GET" and urlparse(self.path).path.rstrip("/") == "/health":
            # Liveness does not observe, settle or persist a business cut. In
            # particular kubelet probes must never queue behind Actor inference.
            if length:
                self.send_error(400, "Health probes do not accept request bodies")
                self.close_connection = True
                return False
            return True
        self._request_scope.enter_context(self._product_transaction(length))
        return True

    @contextmanager
    def _product_transaction(self, length):
        # Product endpoints already consume complete bodies and render finite
        # responses. Stage those bytes at the application boundary, not in the
        # gateway: neither a slow upload nor response backpressure may retain
        # the World lock needed to grant the guest's next native timer.
        incoming, outgoing = self.rfile, self.wfile
        with (
            SpooledTemporaryFile(max_size=1024 * 1024) as body,
            SpooledTemporaryFile(max_size=1024 * 1024) as response,
        ):
            while length:
                chunk = incoming.read(min(length, 65536))
                if not chunk:
                    raise ClientDisconnected("client closed the request body")
                body.write(chunk)
                length -= len(chunk)
            body.seek(0)
            self.rfile, self.wfile = body, response
            try:
                try:
                    with self.server.request_lifecycle(
                        cancelled=self._peer_disconnected
                    ):
                        yield
                except LifecycleCancelled as error:
                    raise ClientDisconnected(str(error)) from error
                finally:
                    self.rfile, self.wfile = incoming, outgoing
                response.seek(0)
                while chunk := response.read(65536):
                    self._write_body(chunk)
                if hasattr(self, "_deferred_product_response"):
                    self._deferred_product_response.stream(self)
            finally:
                if hasattr(self, "_deferred_product_response"):
                    self._deferred_product_response.close()

    def _peer_disconnected(self):
        import select
        import socket

        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            return bool(ready) and not self.connection.recv(
                1, socket.MSG_PEEK | socket.MSG_DONTWAIT
            )
        except BlockingIOError:
            return False
        except (OSError, ValueError):
            return True

    def _health(self):
        healthy = not self.server.engine_state.world.kernel.faulted
        self._json({"ok": healthy}, 200 if healthy else 503)

    def defer_product_response(self, stream):
        """An authorized endpoint may stream only after its transaction ends."""
        if hasattr(self, "_deferred_product_response"):
            raise RuntimeError("a request may have only one deferred response")
        self._deferred_product_response = stream

    def _write_body(self, body: bytes):
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError) as error:
            raise ClientDisconnected("client closed the response connection") from error

    def flush_headers(self):
        if hasattr(self, "_headers_buffer"):
            self._write_body(b"".join(self._headers_buffer))
            self._headers_buffer = []


class PublicHandler(ResponseTransport):
    """Serve only realistic public client surfaces; everything else is 404."""

    def date_time_string(self, timestamp=None):
        # Public responses describe the already committed product state. This
        # accessor never advances time and is also used for error responses.
        from datetime import datetime, timezone
        from email.utils import format_datetime

        instant = datetime.fromisoformat(_get_state().world.clock.iso())
        return format_datetime(instant.astimezone(timezone.utc), usegmt=True)

    def log_message(self, format, *args):
        pass

    def _json(self, obj: Any, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length))

    def _404(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _request_host(self) -> str:
        value = self.headers.get("Host", "").strip().lower()
        if value.startswith("[") and "]" in value:
            return value[1 : value.index("]")].rstrip(".")
        return value.split(":", 1)[0].rstrip(".")

    def _host_app(self, st: EngineState) -> str | None:
        return st.domain_apps.get(self._request_host())

    def _host_allows_app(self, st: EngineState, app_id: str) -> bool:
        host_app = self._host_app(st)
        if host_app is not None:
            return host_app == app_id
        return st.allow_loopback_gui and self._request_host() in {
            "127.0.0.1",
            "::1",
            "localhost",
        }

    def _interface_allows_app(
        self, st: EngineState, app_id: str, interface: str
    ) -> bool:
        from lifeworld.gui.client_sessions import website_selected

        return (
            interface in st.app_interfaces.get(app_id, ())
            and self._host_allows_app(st, app_id)
            and (interface != "gui" or website_selected(st, app_id))
        )

    # ---- GET ----

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if path == "/health":
            self._health()
            return
        qs = parse_qs(parsed.query)
        st = _get_state()

        try:
            st.sync()
            from lifeworld.gui.static_client import (
                serve_client_api,
                serve_product_asset,
            )
            from lifeworld.gui.client_sessions import serve_desktop_api

            from lifeworld.gui.site_protection import serve_route

            if serve_desktop_api(self, st, path):
                return
            if serve_route(self, st, path):
                return
            if serve_client_api(self, st, path):
                return
            if path == "":
                host_app = self._host_app(st)
                if host_app is None or not self._interface_allows_app(
                    st, host_app, "gui"
                ):
                    self._404()
                elif st.world.apps[host_app]._package_manifest.client.mode == "static":
                    from lifeworld.gui.static_client import serve_static

                    serve_static(self, st, host_app, "")
                else:
                    self.send_response(302)
                    self.send_header("Location", f"/gui/{host_app}/")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            elif serve_product_asset(self, st, path):
                pass
            elif path == "/notify":
                unread = qs.get("unread", [""])[0].lower() in ("true", "1")
                msgs = st.world.get_system("communication").get_notifications(
                    st.persona_id, unread_only=unread
                )
                st._note_call("notify")
                self._json(msgs)

            # ---- GUI: service-side rendered web UI ----

            elif path.startswith("/gui/assets/apps/"):
                self._serve_app_asset(st, path)
            elif path.startswith("/gui/assets/icons/"):
                self._serve_app_icon(st, path)
            elif path == "/gui":
                self._serve_gui_home(st)
            elif path.startswith("/gui/"):
                self._serve_gui_page(st, path, qs)

            # ---- MCP: the same products as callable tools ----

            elif path.startswith("/mcp/"):
                self._serve_app_mcp_tools(st, path)

            else:
                self._404()

        except ClientDisconnected:
            raise
        except Exception as e:
            incident_id = _record_incident(e, surface="public_get")
            self._json(
                {
                    "error": _incident_message(incident_id),
                    "code": "temporarily_unavailable",
                },
                503,
            )

    # ---- GUI handlers ----

    def _serve_gui_home(self, st: EngineState) -> None:
        """Render the user's installed application library."""
        host_app = self._host_app(st)
        if (host_app is None and not st.allow_loopback_gui) or (
            host_app is not None and not self._interface_allows_app(st, host_app, "gui")
        ):
            self._404()
            return
        apps = []
        for app_id, app in sorted(st.world.apps.items()):
            if host_app is not None and app_id != host_app:
                continue
            package = app._package_manifest
            if (
                not self._interface_allows_app(st, app_id, "gui")
                or not package.client.website_enabled
            ):
                continue
            apps.append(
                {
                    "app_id": app_id,
                    "name": app.name,
                    "category": package.category,
                    "icon_url": f"/gui/assets/icons/{app_id}.svg",
                }
            )
        html = _gui_env.get_template("home.html").render(
            apps=apps,
            app_name="应用中心",
            app_id="",
            app_category="常用服务",
            theme_color="#2864dc",
            secondary_color="#55a2f2",
            current_user=st.persona_id,
        )
        self._send_html(html)

    def _mcp_app_id(self, st: EngineState, path: str) -> str | None:
        """Resolve /mcp/<app_id>/<leaf> to an app this connection may reach.

        The Host header decides, exactly as it does for the graphical routes: a
        connection to one product's domain sees that product and nothing else.
        An app the task never installed is a 404 rather than an empty tool list,
        because an empty list reads as "this product exists but does nothing"
        and would send an agent looking for features that were never there.
        """
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "mcp":
            return None
        app_id = parts[1]
        if app_id not in st.world.apps or not self._interface_allows_app(
            st, app_id, "cli"
        ):
            return None
        return app_id

    def _serve_app_mcp_tools(self, st: EngineState, path: str) -> None:
        if not path.endswith("/tools"):
            self._404()
            return
        app_id = self._mcp_app_id(st, path)
        if app_id is None:
            self._404()
            return
        prefix = f"{app_id}."
        st._note_call(f"mcp.tools:{app_id}")
        self._json(
            {
                "app": app_id,
                "tools": [
                    tool
                    for tool in st.svc.list_tools()
                    if tool["name"].startswith(prefix)
                ],
            }
        )

    def _serve_app_asset(self, st: EngineState, path: str) -> None:
        import mimetypes

        parts = path.removeprefix("/gui/assets/apps/").split("/", 1)
        if len(parts) != 2:
            self._404()
            return
        app_id, relative = parts
        app = st.world.apps.get(app_id)
        package = getattr(app, "_package_manifest", None)
        if (
            package is None
            or not self._interface_allows_app(st, app_id, "gui")
            or relative not in package.client.assets
        ):
            self._404()
            return
        body = package.client_file(relative).read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type",
            mimetypes.guess_type(relative)[0] or "application/octet-stream",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _serve_app_icon(self, st: EngineState, path: str) -> None:
        app_id = path.rsplit("/", 1)[-1].removesuffix(".svg")
        app = st.world.apps.get(app_id)
        if app is None or not self._interface_allows_app(st, app_id, "gui"):
            self._404()
            return
        package = app._package_manifest
        body = package.client_file(package.client.icon).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _serve_gui_page(
        self, st: EngineState, path: str, qs: dict[str, list[str]]
    ) -> None:
        """Render a GUI page: /gui/<app_id>/<page>?params"""
        parts = path.split("/")
        if len(parts) < 3:
            self._404()
            return
        app_id = parts[2]
        page = parts[3] if len(parts) > 3 else "index"

        if not self._interface_allows_app(st, app_id, "gui"):
            self._404()
            return

        if st.world.apps[app_id]._package_manifest.client.mode == "static":
            from lifeworld.gui.static_client import serve_static

            serve_static(self, st, app_id, "/".join(parts[3:]))
            return

        params = {}
        for k, v in qs.items():
            params[k] = v[0] if v else ""

        try:
            renderer = st._get_renderer(app_id)
            if renderer is None:
                self._404()
                return
            html = renderer.render(page, **params)
            self._send_html(html)
        except ClientDisconnected:
            raise
        except Exception as e:
            incident_id = _record_incident(e, surface=f"gui_render:{app_id}")
            self._send_gui_error(st, app_id, _incident_message(incident_id), 503)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _read_gui_form(self, st: EngineState, app_id: str) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        if length > 12 * 1024 * 1024:
            raise ValueError("上传文件不能超过 12 MB")
        body = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")
        values: dict[str, list[Any]] = {}
        if content_type.startswith("multipart/form-data"):
            from email import policy
            from email.parser import BytesParser

            message = BytesParser(policy=policy.default).parsebytes(
                f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                + body
            )
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if not name:
                    continue
                filename = part.get_filename()
                if filename:
                    safe_name = Path(filename).name
                    suffix = Path(safe_name).suffix.lower()
                    if suffix not in {".pdf", ".png", ".jpg", ".jpeg", ".doc", ".docx"}:
                        raise ValueError("文件格式不支持，请上传常用文档或图片")
                    content = part.get_payload(decode=True) or b""
                    value = st.documents.put(
                        owner_id=st.persona_id,
                        app_id=app_id,
                        display_name=safe_name,
                        mime=part.get_content_type(),
                        content=content,
                        world_time=st.world.clock.iso(),
                    )
                else:
                    content = part.get_payload(decode=True) or b""
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        value = content.decode(charset)
                    except (LookupError, UnicodeDecodeError):
                        value = content.decode("utf-8", "replace")
                values.setdefault(str(name), []).append(value)
        else:
            from urllib.parse import parse_qs

            parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
            values = {key: list(items) for key, items in parsed.items()}
        return {
            key: items if len(items) > 1 else items[0] if items else ""
            for key, items in values.items()
        }

    def _handle_gui_post(self, st: EngineState, path: str) -> None:
        """Handle GUI form POST: /gui/<app_id>/<action>."""
        parts = path.split("/")
        app_id = parts[2]
        action = parts[3]

        if not self._interface_allows_app(st, app_id, "gui"):
            self._404()
            return

        form = self._read_gui_form(st, app_id)

        try:
            renderer = st._get_renderer(app_id)
            if renderer is None:
                self._404()
                return
            outcome = renderer.action(action, form)
            if isinstance(outcome, ActionOutcome):
                result = outcome.result
                redirect = outcome.redirect
                if outcome.tool_name:
                    st._note_call(outcome.tool_name)
            else:
                result, redirect = outcome
            st._save()
            if redirect:
                self.send_response(302)
                self.send_header("Location", redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif (
                isinstance(outcome, ActionOutcome)
                and outcome.success_transition == "receipt"
                and not (isinstance(result, dict) and result.get("error"))
            ):
                presentation = renderer.present_result(result)
                html = renderer.render_receipt(
                    {
                        "app_name": (
                            st.world.apps[app_id].name
                            if app_id in st.world.apps
                            else app_id
                        ),
                        "app_id": app_id,
                        "icon_url": f"/gui/assets/icons/{app_id}.svg",
                        "app_category": renderer.manifest.category,
                        "current_user": st.persona_id,
                        **presentation,
                    }
                )
                self._send_html(html)
            elif isinstance(result, dict) and result.get("error"):
                self._send_gui_error(st, app_id, str(result["error"]), 422)
            else:
                raise RuntimeError(
                    "non-receipt GUI operation returned no product transition"
                )
        except UserMessageError as error:
            self._json({"error": str(error), "code": error.code}, error.status)
        except ToolError as e:
            self._send_gui_error(st, app_id, _safe_error(e), e.status)
        except ValueError as e:
            self._send_gui_error(st, app_id, _safe_error(e), 422)
        except ClientDisconnected:
            raise
        except Exception as e:
            incident_id = _record_incident(e, surface=f"gui_action:{app_id}")
            self._send_gui_error(st, app_id, _incident_message(incident_id), 503)

    def _send_gui_error(
        self, st: EngineState, app_id: str, message: str, status: int
    ) -> None:
        app_name = st.world.apps[app_id].name if app_id in st.world.apps else "服务"
        safe_app_name = html_lib.escape(app_name)
        safe_message = html_lib.escape(message)
        safe_app_id = html_lib.escape(app_id, quote=True)
        body = (
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            f"<title>{safe_app_name}</title><style>"
            "body{margin:0;background:#f3f6f4;color:#203a36;font:16px/1.6 "
            '-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}'
            ".card{max-width:520px;margin:12vh auto;background:#fff;padding:34px;"
            "border-radius:18px;box-shadow:0 18px 55px #17393625}"
            "a{display:inline-block;margin-top:16px;color:#176f61}</style>"
            f'<main class="card"><h1>{safe_app_name}</h1><p>{safe_message}</p>'
            f'<a href="/gui/{safe_app_id}/">返回应用</a></main></html>'
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _handle_app_mcp_call(self, st: EngineState, path: str, body: dict) -> None:
        """Call one product tool, refusing anything outside this product.

        The tool name must be prefixed with the app the connection reached, so a
        connection to one product cannot operate another by naming its tools.
        That is the same boundary the graphical surface gets from the browser's
        origin, expressed for a caller that has no browser.
        """
        if not path.endswith("/call"):
            self._404()
            return
        app_id = self._mcp_app_id(st, path)
        if app_id is None:
            self._404()
            return
        tool = str(body.get("tool", ""))
        if not tool.startswith(f"{app_id}."):
            self._json(
                {
                    "error": f"{tool!r} is not a tool of this application",
                    "code": "tool_outside_application",
                },
                403,
            )
            return
        arguments = body.get("args")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            self._json(
                {"error": "args must be an object", "code": "invalid_arguments"}, 400
            )
            return
        result = st.svc.call_tool(tool, arguments, source="app-mcp")
        st._note_call(f"mcp.call:{tool}")
        st._save()
        self._json(result)

    # ---- POST ----

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        st = _get_state()

        try:
            st.sync()
            from lifeworld.gui.static_client import serve_client_api
            from lifeworld.gui.client_sessions import serve_desktop_api

            from lifeworld.gui.site_protection import serve_route

            if serve_desktop_api(self, st, path, post=True):
                return
            if serve_route(self, st, path, post=True):
                return
            if serve_client_api(self, st, path, post=True):
                return
            # GUI actions submit application/x-www-form-urlencoded bodies.
            # Route them before _read_body(), which consumes JSON request
            # bodies and would otherwise drain the form payload.
            if path.startswith("/gui/") and len(path.split("/")) >= 4:
                self._handle_gui_post(st, path)
                return

            body = self._read_body()

            if path == "/ask_user":
                # Native Ask tools keep one request identity across transport retries.
                if not isinstance(body, dict) or set(body) != {"message", "request_id"}:
                    self._json(
                        {"error": "dialogue requires exactly message and request_id"},
                        400,
                    )
                    return
                message = body["message"]
                if not message:
                    self._json({"error": "请输入内容"}, 400)
                    return
                out = st.world.actor_runtime.ask(
                    st.persona_id, message, request_id=body["request_id"]
                )
                st._note_call("chat_with_user")
                st._save()
                self._json(out)

            elif path.startswith("/mcp/"):
                self._handle_app_mcp_call(st, path, body)

            else:
                self._404()

        except ToolError as e:
            self._json({"error": _safe_error(e), "code": e.code}, e.status)
        except ActorModelError:
            self._json(
                {"error": "The contact service is temporarily unavailable."}, 503
            )
        except (DialogueRequestError, UserMessageError) as error:
            self._json({"error": str(error), "code": error.code}, error.status)
        except ClientDisconnected:
            raise
        except Exception as e:
            incident_id = _record_incident(e, surface="public_post")
            self._json(
                {
                    "error": _incident_message(incident_id),
                    "code": "temporarily_unavailable",
                },
                503,
            )


# =============================================================================
# Privileged API handler — :8079
# =============================================================================


class PrivilegedHandler(ResponseTransport):
    """Full access for the verifier and trusted controller."""

    protocol_version = "HTTP/1.1"
    # Small streamed heartbeats/results must not wait for a delayed TCP ACK.
    disable_nagle_algorithm = True

    def log_message(self, format, *args):
        pass

    def _json(self, obj: Any, status: int = 200, *, compact: bool = False):
        body = json.dumps(
            obj,
            ensure_ascii=False,
            **({"separators": (",", ":")} if compact else {"indent": 2}),
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write_body(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length))

    def do_GET(self):
        if urlparse(self.path).path.rstrip("/") == "/health":
            self._health()
            return
        state = _get_state()
        from lifeworld.server.terminal_artifacts import (
            TERMINAL_ARTIFACT_PATHS,
            terminal_artifact,
        )

        path = urlparse(self.path).path.rstrip("/")
        if path in TERMINAL_ARTIFACT_PATHS:
            from lifeworld.server.long_response import stream_json_response

            def read_artifact():
                from copy import deepcopy

                with state.coordinator.lifecycle("http:artifact:" + path[1:]):
                    state.world.kernel.ensure_healthy()
                    if path != "/persisted-state":
                        state.sync()
                    result = terminal_artifact(state, path)
                    # Encoding happens after releasing the gate. Detach live
                    # projection references; persisted snapshots already own
                    # their fully recovered tree.
                    return result if path == "/persisted-state" else deepcopy(result)

            stream_json_response(self, read_artifact)
            return
        if urlparse(self.path).path.rstrip("/") == "/user_messages":
            try:
                state.world.kernel.ensure_healthy()
                query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                values = query.get("after_sequence", ["0"])
                if len(values) != 1:
                    raise UserMessageError("after_sequence must occur once")
                raw = values[0]
                try:
                    after = int(raw)
                    if str(after) != raw or after < 0:
                        raise ValueError
                except ValueError as error:
                    raise UserMessageError(
                        "after_sequence must be a nonnegative integer"
                    ) from error
                result = state._durable_state.pending_user_messages(after)
                self._json(result)
            except UserMessageError as error:
                self._json({"error": str(error), "code": error.code}, error.status)
            except ClientDisconnected:
                raise
            except Exception as error:
                self._json({"error": str(error)}, 500)
            return
        if urlparse(self.path).path.rstrip("/") in {"/quiescence", "/quiescence/wait"}:
            from lifeworld.server.quiescence_endpoint import route  # I-17

            return route(self, state)
        if urlparse(self.path).path.rstrip("/") == "/runtime-health":
            from lifeworld.kernel.component_faults import component_health

            # Controller liveness must remain readable after fail-stop and while
            # a business lifecycle is busy. It neither settles nor starts time.
            # The Kernel publishes its sticky incident as one immutable record.
            fault = state.world.kernel.fault
            incident = (
                {key: fault[key] for key in ("incident_id", "code", "phase", "message")}
                if fault is not None
                else None
            )
            actors = (
                state.world.actor_runtime.failure_health()
                if state.world.actor_runtime is not None
                else None
            )
            components = component_health(state.world)
            # Retirement at the owning Trial's deadline is a controller action,
            # not a failed Actor inference. Keep its audit rows, but apply the
            # same exact classification used by Harbor's live/final evaluator.
            # Unretained failures and every other cancellation remain faults.
            retired = (
                sum(
                    row.get("owner") == "controller"
                    and row.get("status") == "CANCELLED"
                    and row.get("error_code") == "actor_trial_cancelled"
                    for row in actors["failures"]
                )
                if actors is not None
                else 0
            )
            self._json(
                {
                    "ok": incident is None
                    and (
                        actors is None
                        or (
                            actors["failure_count"] == retired
                            and actors["model_service_failure_count"] == 0
                        )
                    )
                    and components["failure_count"] == 0,
                    "incident": incident,
                    "actors": actors,
                    "components": components,
                }
            )
            return
        with state.coordinator.lifecycle("http:privileged:get"):
            self._do_GET()

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        if path in {
            "/ask_user",
            "/ask_user_async",
            "/phase_delivery",
            "/user_messages/accept",
            "/human-turn",
        }:
            from lifeworld.server.long_response import stream_json_response

            try:
                body = self._read_body()
                fields = (
                    {"message", "request_id"}
                    if path
                    in {
                        "/ask_user",
                        "/ask_user_async",
                        "/phase_delivery",
                        "/human-turn",
                    }
                    else {"message_id", "receipt"}
                )
                # I-17: /phase_delivery may opt into a structured outcome.
                if path == "/phase_delivery" and type(body) is dict:
                    fields = fields | ({"classify"} & set(body))
                if type(body) is not dict or set(body) != fields or (
                    body.get("classify", False) is not True
                    and "classify" in body
                ):
                    raise ValueError(
                        "user operation fields do not match the current contract"
                    )
            except (ValueError, UnicodeError) as error:
                self._json({"error": str(error), "code": "user_operation_invalid"}, 400)
                return
            state = _get_state()

            def user_operation():
                with state.coordinator.lifecycle("http:" + path[1:]):
                    state.world.kernel.ensure_healthy()
                    # An asynchronous question never waits for an Actor inference,
                    # including one started by an earlier question in the same
                    # native tool call. The event remains queued durably and is
                    # settled by the next owner lifecycle.
                    if (
                        path != "/ask_user_async"
                        or not state.world.actor_runtime.has_pending_inference()
                    ):
                        state.sync()
                    if path == "/ask_user_async":
                        result = state.world.actor_runtime.ask_async(
                            state.persona_id,
                            body["message"],
                            request_id=body["request_id"],
                        )
                        state._note_call("ask_user_async")
                    elif path == "/phase_delivery":
                        result = state.world.actor_runtime.ask(
                            state.persona_id,
                            body["message"],
                            request_id=body["request_id"],
                            allow_no_reply=True,
                            classify=body.get("classify", False),
                        )
                        state._note_call("ask_user:" + body["request_id"])
                    elif path in {"/ask_user", "/human-turn"}:
                        if (
                            path == "/human-turn"
                            and os.environ.get("LIFEWORLD_USER_MODE") != "human"
                        ):
                            raise ValueError("Human user mode is not enabled")
                        result = state.world.actor_runtime.ask(
                            state.persona_id,
                            body["message"],
                            request_id=body["request_id"],
                            _event_type="HumanOperatorTurn"
                            if path == "/human-turn"
                            else "UserMessageDelivered",
                        )
                        state._note_call("ask_user:" + body["request_id"])
                    else:
                        receipt = state.world.actor_runtime.accept_user_message(
                            body["message_id"], body["receipt"]
                        )
                        state._note_call("user_messages.accept:" + body["message_id"])
                        result = {
                            "accepted": True,
                            "message_id": body["message_id"],
                            "receipt": receipt,
                        }
                    state._save()
                    return result

            stream_json_response(self, user_operation)
            return
        if path in {
            "/native-time/bind",
            "/native-time/state",
            "/native-time/settle",
            "/settle-current",
        }:
            try:
                body = self._read_body()
                fields = (
                    set()
                    if path == "/settle-current"
                    else {"run_id", "request_sequence", "minimum_ns", "relative_ns"}
                    if path == "/native-time/settle"
                    else {"run_id"}
                )
                if type(body) is not dict or set(body) != fields:
                    raise NativeTimeError(
                        "native time request fields do not match the current contract"
                    )
            except (ValueError, ToolError) as error:
                self._json({"error": str(error), "code": "native_time_invalid"}, 400)
                return
            state = _get_state()

            def operate():
                with state.coordinator.lifecycle("http:native-time"):
                    clock = NativeWorldTime(state.coordinator)
                    if path == "/native-time/bind":
                        result = clock.bind(body["run_id"])
                    elif path == "/native-time/state":
                        return clock.state(body["run_id"])
                    elif path == "/native-time/settle":
                        result = clock.settle(**body)
                    else:
                        clock.settle_current()
                        result = {
                            "settled": True,
                            "world_time": state.world.clock.iso(),
                        }
                    if path == "/native-time/settle":
                        state._save(
                            skip_clock_only=not clock.last_settlement_requires_save
                        )
                    elif path in {"/native-time/bind", "/settle-current"}:
                        state._save()
                    return result

            if path == "/native-time/state":
                try:
                    self._json(operate())
                except NativeTimeError as error:
                    self._json({"error": str(error), "code": error.code}, error.status)
            else:
                from lifeworld.server.long_response import stream_json_response

                stream_json_response(self, operate)
            return
        state = _get_state()
        cut = (
            state._durable_state.native_world_sec
            if path == "/agent-trajectory"
            else None
        )
        if cut is not None:
            # Observation storage has its own durable ledger/lock. Waiting for
            # the business gate here makes a healthy Actor model call exhaust
            # the controller's ingestion deadline. Use the last fsynced cut so
            # this journal can also recover if the in-progress cut fails.
            try:
                state.world.kernel.ensure_healthy()
                state._save_native_ingress_cut()
                cut = state._durable_state.native_world_sec
                self._append_agent_trajectory(state, self._read_body(), world_sec=cut)
            except ClientDisconnected:
                raise
            except Exception as error:
                self._json({"error": str(error), "trace": traceback.format_exc()}, 500)
            return
        with state.coordinator.lifecycle("http:privileged:post"):
            self._do_POST()

    def _append_agent_trajectory(self, state, body, *, world_sec=None):
        try:
            if type(body) is not dict or set(body) != {"events"}:
                raise ValueError("agent observations require exactly events")
            if not isinstance(body["events"], list):
                raise ValueError("events must be a list")
            result = state.world.actor_runtime.append_agent_trajectory(
                body["events"], source_id="harbor-agent-trajectory", world_sec=world_sec
            )
        except (ValueError, TypeError) as error:
            self._json({"error": str(error), "code": "agent_observation_invalid"}, 400)
            return
        self._json(result)

    def _interface_allows_app(
        self, st: EngineState, app_id: str, interface: str
    ) -> bool:
        return interface in st.app_interfaces.get(app_id, ()) and self._host_allows_app(
            st, app_id
        )

    # ---- GET ----

    def _do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)
        st = _get_state()

        try:
            st.sync()
            if path == "/health":
                self._json({"ok": True, "world_time": st.world.clock.iso()})

            elif path == "/packages/records":
                from lifeworld.verifier.package_records import (
                    PackageEvidenceError,
                    package_record_catalog,
                    project_package_records,
                )

                instance_id = qs.get("instance_id", [""])[0]
                record_type = qs.get("record_type", [""])[0]
                if not instance_id and not record_type:
                    self._json({"records": package_record_catalog(st.world)})
                else:
                    try:
                        self._json(
                            project_package_records(
                                st.world,
                                instance_id=instance_id,
                                record_type=record_type,
                                where=json.loads(qs.get("where", ["{}"])[0]),
                                offset=int(qs.get("offset", ["0"])[0]),
                                limit=int(qs.get("limit", ["100"])[0]),
                            )
                        )
                    except (ValueError, PackageEvidenceError) as exc:
                        self._json({"error": str(exc)}, 400)

            elif path == "/notify":
                unread = qs.get("unread", [""])[0].lower() in ("true", "1")
                msgs = st.world.get_system("communication").get_notifications(
                    st.persona_id, unread_only=unread
                )
                self._json(msgs)

            elif path == "/app-help":
                app_cmd = qs.get("app", [""])[0]
                app_id = APP_MAP.get(app_cmd, app_cmd)
                tools = [
                    t for t in st.svc.list_tools() if t["name"].startswith(f"{app_id}.")
                ]
                desc = APP_DESCS.get(app_cmd, app_id)
                self._json({"app": app_cmd, "description": desc, "tools": tools})

            elif path == "/tools":
                self._json(
                    [
                        {"name": t["name"], "description": t["description"]}
                        for t in st.svc.list_tools()
                    ]
                )

            elif path == "/runtime-metrics":
                self._json({"lifecycles": st.coordinator.samples()})

            else:
                self._json({"error": f"unknown path: {path}"}, 404)

        except UserMessageError as error:
            self._json({"error": str(error), "code": error.code}, error.status)
        except ClientDisconnected:
            raise
        except Exception as e:
            import traceback

            self._json({"error": str(e), "trace": traceback.format_exc()}, 500)

    # ---- POST ----

    def _do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        st = _get_state()

        try:
            st.sync()
            body = self._read_body()

            if path == "/client-installation":
                from lifeworld.gui.client_sessions import installation_payload

                self._json(installation_payload(st, body))

            elif path == "/client-session/revoke":
                if set(body) != {"app_id"}:
                    raise ValueError("revoke requires app_id")
                st.environment_package.app(body["app_id"])
                st.client_sessions.revoke(body["app_id"])
                self._json({"revoked": True})

            elif path in {"/questions/status", "/questions/deliver", "/questions/release"}:
                # v3.6 I-21: the native question tool polls its question within
                # its fixed window and returns an answer in the tool result;
                # release ends the tool's claim when the window closes.
                if set(body) != {"question_id"} or not isinstance(
                    body["question_id"], str
                ):
                    raise ValueError("question operations take only question_id")
                runtime = st.world.actor_runtime
                self._json(
                    runtime.question_status(body["question_id"])
                    if path == "/questions/status"
                    else runtime.deliver_question_answer(body["question_id"])
                    if path == "/questions/deliver"
                    else runtime.release_question(body["question_id"])
                )
                if path == "/questions/deliver":
                    st._save()

            elif path == "/browser-sessions":
                # I-19: device cookies for the closed browser profile. The
                # controller writes them as trusted work before the Agent
                # starts; the response must never be logged.
                if body:
                    raise ValueError("browser sessions take no parameters")
                from lifeworld.gui.site_protection import seed_browser_sessions

                self._json(seed_browser_sessions(st), compact=True)

            elif path == "/browser-sessions/withdraw":
                # I-19 degrade: the cookies could not be written into the
                # browser profile, so no browser holds these device sessions.
                if body:
                    raise ValueError("browser sessions take no parameters")
                from lifeworld.gui.site_protection import withdraw_browser_sessions

                self._json(withdraw_browser_sessions(st))

            elif path == "/preview/resume":
                if not st.preview_enabled:
                    self._json({"error": "unknown path: /preview/resume"}, 404)
                    return
                self._json(st.resume_preview())

            elif path == "/call":
                tool = body.get("tool", "")
                args = body.get("args", {})
                result = st.svc.call_tool(tool, args)
                if isinstance(result, dict):
                    result["_world_time"] = st.world.clock.iso()
                st._save()
                self._json(result)

            elif path == "/agent-trajectory":
                self._append_agent_trajectory(st, body)

            else:
                self._json({"error": f"unknown path: {path}"}, 404)

        except ToolError as e:
            self._json({"error": str(e), "code": e.code}, e.status)
        except ActorModelError as error:
            self._json({"error": str(error), "failure": error.failure()}, 502)
        except (DialogueRequestError, UserMessageError) as error:
            self._json({"error": str(error), "code": error.code}, error.status)
        except ClientDisconnected:
            raise
        except Exception as e:
            import traceback

            self._json({"error": str(e), "trace": traceback.format_exc()}, 500)


# =============================================================================
# Entry point — start both servers
# =============================================================================


class CoordinatedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded transport with one shared World lifecycle gate."""

    daemon_threads = True

    def __init__(
        self,
        address,
        handler,
        state: EngineState,
        *,
        coordinate_requests: bool = True,
    ):
        if coordinate_requests and not issubclass(handler, ResponseTransport):
            raise TypeError("coordinated HTTP requires the product request transport")
        self.engine_state = state
        self.coordinate_requests = coordinate_requests
        super().__init__(address, handler)

    @contextmanager
    def request_lifecycle(self, *, cancelled=None):
        listener = int(self.server_address[1])
        with self.engine_state.coordinator.lifecycle(
            f"http:{listener}", cancelled=cancelled
        ):
            try:
                yield
            finally:
                state = self.engine_state
                if (
                    not state.world.kernel.faulted
                    and state._durable_state.needs_component_save(state.world)
                ):
                    state._save()

    def finish_request(self, request, client_address):
        try:
            super().finish_request(request, client_address)
        except ClientDisconnected:
            # Do not send a second response, mislabel transport cancellation as
            # an Engine defect, or retry an operation whose effects may exist.
            print(
                json.dumps({"event": "lifeworld_client_disconnected"}),
                file=sys.stderr,
                flush=True,
            )


def main():
    public_port = int(os.environ.get("ENGINE_PORT", "8080"))
    priv_port = int(os.environ.get("ENGINE_PRIVILEGED_PORT", "8079"))

    # Build the world before binding any port. The readiness probe hits
    # /health, so the port must not accept traffic until the world is up.
    state = _get_state()

    priv_server = CoordinatedThreadingHTTPServer(
        ("0.0.0.0", priv_port),
        PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    threading.Thread(target=priv_server.serve_forever, daemon=True).start()
    print(f"[engine] privileged API on :{priv_port}", file=sys.stderr, flush=True)

    public_server = CoordinatedThreadingHTTPServer(
        ("0.0.0.0", public_port), PublicHandler, state
    )
    print(f"[engine] public API on :{public_port}", file=sys.stderr, flush=True)
    try:
        public_server.serve_forever()
    finally:
        public_server.server_close()
        priv_server.shutdown()
        priv_server.server_close()
        state.close()


if __name__ == "__main__":
    main()
