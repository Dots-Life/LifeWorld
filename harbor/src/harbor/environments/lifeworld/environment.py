from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import tempfile
import time
from datetime import UTC, datetime
from inspect import isawaitable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from uuid import uuid4

from harbor.agents.lifeworld.events import EVENTS_FILENAME, project, validate_event
from harbor.environments.base import BaseEnvironment
from harbor.environments.cua import as_bool
from harbor.environments.cua import shell as vm_shell
from harbor.environments.cua.cua_client import CuaCommandError, CuaTransportError
from harbor.environments.health import HealthCheck
from harbor.environments.lifeworld.file_artifacts import (
    ArtifactSnapshotError,
    ArtifactSnapshots,
    require_pdf_extractors,
)
from harbor.environments.lifeworld.artifact_schema import (
    implicit_document_policy,
    validate_artifacts,
)

from harbor.environments.lifeworld.desktop_filesystem import (
    DesktopFilesystemMaterializer,
)
from harbor.environments.lifeworld.desktop_recording import (
    DesktopRecordingConfig,
    DesktopRecordingController,
)
from harbor.environments.lifeworld.engine_runtime import (
    EngineHttpError,
    EngineRuntimeConfig,
    EnginePodIdentityLostError,
    LifeWorldEngineRuntime,
)
from harbor.environments.lifeworld.runtime_capabilities import (
    APP_GUI,
    APP_MCP,
    CAPABILITY_CATALOG_SCHEMA_ID,
    COMPUTER_CUA,
    COMPUTER_SHELL,
    EXPLICIT_FINAL_MESSAGE,
    ORDINARY_SLEEP,
    SHARED_MODEL_SERVICE,
    SYNC_ASK_USER,
    NATIVE_USER_INPUT,
    TRAJECTORY_SYNC,
)
from harbor.environments.lifeworld.terminal_recording import (
    TerminalRecordingComposer,
)
from harbor.environments.lifeworld.verifier import (
    LifeWorldTaskVerifier,
    RuntimeJudgeClient,
)
from harbor.environments.lifeworld.actor_failures import actor_execution_failures
from harbor.environments.lifeworld.component_failures import (
    component_execution_failures,
)
from harbor.environments.lifeworld.guest_runtime import (
    CuaGuestRuntime,
    GuestRuntime,
    guest_runtime_for,
)
from harbor.environments.lifeworld.native_transfer import NativePersonaTransfer
from harbor.models.environment_type import EnvironmentType
from harbor.models.verifier.result import VerifierResult
from harbor.models.trial.outcome import (
    ClassifiedTrialError,
    EvaluatorFaultError,
    EvidenceFaultError,
    WorldEngineFaultError,
)
from harbor.utils.env import resolve_env_vars
from harbor_cua.guest_paths import BROWSER_PROFILE, SESSIONS_ROOT
from harbor.trial.agent_final_message import deliver_agent_final_message

if TYPE_CHECKING:
    from harbor.models.task.task import Task
    from harbor.models.trial.paths import TrialPaths

_ENGINE_ENV_KEYS = {
    "LIFEWORLD_APP_RELEASE",
    "LIFEWORLD_ACTOR_LLM_TIMEOUT_SEC",
    "LIFEWORLD_HUMAN_WAIT_TIMEOUT_SEC",
    "LIFEWORLD_SEED",
    "LIFEWORLD_TIMEZONE",
    "LIFEWORLD_LOCALE",
    "LIFEWORLD_TASK_PACKAGE",
    "LIFEWORLD_WORKSPACE_SPEC",
}
FAST_FORWARD_SLEEP_SECONDS = 10 * 365 * 24 * 60 * 60
_DESKTOP_APPS_ENV_KEY = "LIFEWORLD_DESKTOP_APPS"
_CONTROLLER_RUNTIME_FILENAME = ".lifeworld-controller.json"
_APP_ID_RE = re.compile(r"[a-z][a-z0-9_-]*")
#: Mirrors the World's own profile alphabet: these names become environment
#: variable segments in the Engine.
_ACTOR_MODEL_PROFILE_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
#: The profile every actor uses unless its Task names another. It keeps the
#: unprefixed variable names, so a single-model deployment configures nothing.
_DEFAULT_ACTOR_MODEL_PROFILE = "default"


def _actor_model_profile_env_prefix(profile: str) -> str:
    """The Engine environment prefix carrying one profile's configuration.

    Must agree with `lifeworld.actors.model.actor_model_profile_env_prefix`: the
    controller writes these names and the Engine reads them, so a divergence
    would look like a profile that was configured but never resolved.
    """
    normalized = str(profile or _DEFAULT_ACTOR_MODEL_PROFILE).strip()
    if not normalized or normalized == _DEFAULT_ACTOR_MODEL_PROFILE:
        return "LIFEWORLD_ACTOR_LLM"
    if not _ACTOR_MODEL_PROFILE_RE.fullmatch(normalized):
        raise ValueError(f"invalid actor model profile name: {profile!r}")
    return f"LIFEWORLD_ACTOR_LLM__{normalized.upper().replace('-', '_')}"


_APP_DOMAIN_RE = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}"
)
_APP_NAMES = {
    "travel": "旅途星球",
    "visa": "签通",
    "insurance": "安盾",
    "bank": "鼎信银行",
    "shop": "优选",
    "food": "悠享",
    "medical": "康佑",
    "reno": "造家",
    "docs": "文档管家",
    "ugc": "小记",
    "gov": "市民通",
    "maps": "寻路",
    "taxi": "即达",
    "fabric": "布易",
    "factory": "云工厂",
    "studio": "光影",
}
_APP_DOMAINS = {
    "travel": "lvtu.cn",
    "visa": "qiantong.cn",
    "insurance": "andun.cn",
    "bank": "dingxinbank.cn",
    "shop": "youxuan.cn",
    "food": "youxiang.cn",
    "medical": "kangyou.cn",
    "reno": "zaojia.cn",
    "docs": "wenjianguanjia.cn",
    "ugc": "xiaoji.cn",
    "gov": "shimin.cn",
    "maps": "xunlu.cn",
    "taxi": "jida.cn",
    "fabric": "buyi.cn",
    "factory": "yungongchang.cn",
    "studio": "guangying.cn",
}
_APP_ICONS = {app_id: f"application-{app_id}" for app_id in _APP_NAMES}


def public_launcher_name(app) -> str:
    """Desktop file, window-class and icon stem an ordinary install would use.

    Derived from the product's public domain (``chenghelearn.cn`` ->
    ``chenghelearn``), never the internal package id (``sk29-study``), which
    agents read in ~/Desktop and the window list (v3.6 F-11).
    """
    stem = app.domain.split(".", 1)[0].lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", stem):
        raise ValueError(f"invalid public launcher name for {app.app_id!r}")
    return stem

_AGENT_ENV_PREFIXES = (
    "LIFEWORLD_",
    "ENGINE_",
    "APP_GATEWAY",
    "APP_SESSION",
    "SYSTEM_CLOCK_",
    "NEX_",
    "ALIYUN_",
    "KUBECONFIG",
)


def _atomic_write_bytes(path: Path, data: bytes, *, durable: bool = True) -> None:
    """Atomically publish; authoritative artifacts remain durable by default."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        os.replace(temporary, path)
        if durable:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _atomic_write_json(path: Path, value: Any, *, durable: bool = True) -> None:
    _atomic_write_bytes(
        path,
        (
            json.dumps(
                value,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8"),
        durable=durable,
    )


def _atomic_write_clock_observation(path: Path, value: Any) -> None:
    # Reconstructible UI telemetry is not an authoritative World or evaluation
    # receipt. Keep atomic replacement, but avoid forcing two shared-filesystem
    # durability barriers on every health tick of every concurrent Trial.
    _atomic_write_json(path, value, durable=False)


def _append_jsonl(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                value,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            + "\n"
        )
        stream.flush()
        os.fsync(stream.fileno())


def _fast_forward_progress(
    current: Any,
    *,
    start_world_ns: int | None,
    previous: Any = None,
    total_host_elapsed_ns: int | None = None,
    host_interval_ns: int | None = None,
):
    """Annotate one fast-forward observation with cumulative and interval rates."""
    if not isinstance(current, dict) or current.get("status") != "captured":
        return current
    clock = current.get("clock")
    if not isinstance(clock, dict):
        return current

    current_world_ns = current.get("world_now_ns")
    world_advance_ns = (
        current_world_ns - start_world_ns
        if type(current_world_ns) is int and type(start_world_ns) is int
        else None
    )
    previous_world_ns = (
        previous.get("world_now_ns")
        if isinstance(previous, dict) and previous.get("status") == "captured"
        else None
    )
    world_advance_ns_delta = (
        current_world_ns - previous_world_ns
        if type(current_world_ns) is int and type(previous_world_ns) is int
        else None
    )
    result = {
        **current,
        "world_advance_ns": world_advance_ns,
        "world_advance_ns_delta": world_advance_ns_delta,
        "fast_forward_ns": clock.get("fast_forward_ns"),
        "world_cut_ns": clock.get("world_cut_ns"),
        "world_lag_ns": clock.get("world_lag_ns"),
        "world_settlements": clock.get("world_settlements"),
        "unchanged_world_cuts": clock.get("unchanged_world_cuts"),
        "paced_world_deferrals": clock.get("paced_world_deferrals"),
        "grants": clock.get("grants"),
        "may_jump": (clock.get("authority") or {}).get("may_jump"),
        "blocked_by": (clock.get("authority") or {}).get("blocked_by"),
        "blockers": clock.get("blockers"),
        "next_native_deadline_ns": (clock.get("authority") or {}).get("deadline_ns"),
        "last_drive_decision": clock.get("last_drive_decision"),
    }
    if isinstance(previous, dict) and previous.get("status") == "captured":
        previous_clock = previous.get("clock") or {}
        for key in (
            "fast_forward_ns",
            "world_settlements",
            "unchanged_world_cuts",
            "paced_world_deferrals",
            "grants",
        ):
            before = previous_clock.get(key)
            after = clock.get(key)
            result[key + "_delta"] = (
                after - before if type(before) is int and type(after) is int else None
            )
    if type(total_host_elapsed_ns) is int and total_host_elapsed_ns > 0:
        result["world_to_host_ratio"] = (
            world_advance_ns / total_host_elapsed_ns
            if type(world_advance_ns) is int
            else None
        )
    if type(host_interval_ns) is int and host_interval_ns > 0:
        result["world_to_host_interval_ratio"] = (
            world_advance_ns_delta / host_interval_ns
            if type(world_advance_ns_delta) is int
            else None
        )
    return result


def _browser_argv(command: tuple[str, ...] | list[str], *, url: str) -> list[str]:
    """Keep the image-managed browser fixed for the entire guest session.

    Chrome's background-networking switch also bypasses UpgradeDetector::Init;
    disabling component updates alone does not suppress the outdated popup.
    Apply here so explicit commands from existing compiled jobs are covered too.
    """
    argv = [item.format(url=url) for item in command]
    if Path(argv[0]).name in {
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
    }:
        flags = ("--disable-background-networking", "--disable-component-update")
        argv[1:1] = [flag for flag in flags if flag not in argv]
    return argv


def _argv(
    value: Any, *, name: str, default: list[str] | None = None
) -> tuple[str, ...]:
    if value is None:
        value = default or []
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{name} must be an argv list")
    if not all(isinstance(item, str) for item in value):
        raise TypeError(f"{name} must contain only strings")
    return tuple(value)


_MAX_TRAJECTORY_POST_BYTES = 256 * 1024
# A deferred observation is at most about one World second ahead of the last
# committed cut; a healthy World commits the next cut well within this bound.
_TRAJECTORY_DRAIN_TIMEOUT_SEC = 300.0
_TRAJECTORY_REQUEST_TIMEOUT_SEC = 120
_TRAJECTORY_DRAIN_POLL_SEC = 0.5
_WORLD_HEALTH_ATTEMPTS = 12
_WORLD_HEALTH_TIMEOUT_SEC = 15
_WORLD_HEALTH_RETRY_DELAY_SEC = 2


def _trajectory_event_batches(
    events: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    batch: list[dict[str, Any]] = []
    envelope_bytes = len(b'{"events":[]}')
    size = envelope_bytes
    for event in events:
        event_bytes = len(
            json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if envelope_bytes + event_bytes > _MAX_TRAJECTORY_POST_BYTES:
            raise ValueError("one projected trajectory event exceeds POST byte limit")
        additional = event_bytes + int(bool(batch))
        if size + additional > _MAX_TRAJECTORY_POST_BYTES:
            batches.append(batch)
            batch = []
            size = envelope_bytes
        size += event_bytes + int(bool(batch))
        batch.append(event)
    if batch:
        batches.append(batch)
    return batches


def _health_transport_unavailable(error) -> bool:
    cause = error.__cause__
    if isinstance(cause, TimeoutError):
        return True
    status = getattr(cause, "status_code", None)
    return (
        type(cause).__name__ == "WebSocketBadStatusException"
        and isinstance(status, int)
        and status >= 500
    )


# The guest reaches product and model gateways on one private address; the
# agent sees ordinary domain names served by the guest's local resolver.
GUEST_GATEWAY = "192.168.254.1"
GUEST_MODEL_HOST = "assistant.home.arpa"


def guest_product_domains(env) -> list[str]:
    """Domains the guest resolves locally and the product gateway certifies.

    The carrier's TLS identities and the later /bootstrap/configure request
    must carry the same set; the guest rejects any difference.
    """
    return [app.domain for app in env._desktop_apps] + [GUEST_MODEL_HOST]


@dataclass(frozen=True)
class DesktopApp:
    app_id: str
    name: str
    domain: str
    icon: str
    gui_client: dict = field(
        default_factory=lambda: {
            "variant": "website",
            "kind": "website",
            "adapter": "renderer",
        }
    )


def _desktop_apps(value: str | None) -> tuple[DesktopApp, ...]:
    if value is None or not value.strip():
        payload: Any = [
            {"id": app_id, "name": name} for app_id, name in _APP_NAMES.items()
        ]
    else:
        try:
            payload = json.loads(value)
        except json.JSONDecodeError as error:
            raise ValueError("LIFEWORLD_DESKTOP_APPS must be a JSON array") from error
    if not isinstance(payload, list):
        raise ValueError("LIFEWORLD_DESKTOP_APPS must be a JSON array")

    from .client_delivery import validate_selection

    apps: list[DesktopApp] = []
    seen: set[str] = set()
    for item in payload:
        if isinstance(item, str):
            app_id = item.strip()
            name = _APP_NAMES.get(app_id, "")
            domain = _APP_DOMAINS.get(app_id, "")
        elif isinstance(item, dict):
            app_id = str(item.get("id", "")).strip()
            name = str(item.get("name", _APP_NAMES.get(app_id, ""))).strip()
            domain = str(item.get("domain", _APP_DOMAINS.get(app_id, ""))).strip()
        else:
            raise ValueError("desktop app entries must be strings or objects")
        if not _APP_ID_RE.fullmatch(app_id):
            raise ValueError(f"invalid LifeWorld desktop app: {app_id!r}")
        if not name or len(name) > 80 or any(char in name for char in "\r\n"):
            raise ValueError(f"invalid display name for desktop app {app_id!r}")
        if not _APP_DOMAIN_RE.fullmatch(domain):
            raise ValueError(f"invalid domain for desktop app {app_id!r}")
        if app_id in seen:
            raise ValueError(f"duplicate LifeWorld desktop app: {app_id}")
        seen.add(app_id)
        apps.append(
            DesktopApp(
                app_id=app_id,
                name=name,
                domain=domain,
                icon=_APP_ICONS.get(app_id, f"application-{app_id}"),
                gui_client=validate_selection(
                    item.get(
                        "gui_client",
                        {
                            "variant": "website",
                            "kind": "website",
                            "adapter": "renderer",
                        },
                    )
                    if isinstance(item, dict)
                    else {
                        "variant": "website",
                        "kind": "website",
                        "adapter": "renderer",
                    }
                ),
            )
        )
    if not apps:
        raise ValueError("LIFEWORLD_DESKTOP_APPS must install at least one app")
    return tuple(apps)


def _engine_task_package_relative(value: str) -> str:
    path = PurePosixPath(value)
    if not path.is_absolute() or path.parts[:2] != ("/", "task"):
        raise ValueError("LIFEWORLD_TASK_PACKAGE must be below /task")
    relative = path.relative_to("/task")
    if not relative.parts or ".." in relative.parts:
        raise ValueError("LIFEWORLD_TASK_PACKAGE must name a task subdirectory")
    return relative.as_posix()


# The closed set of desktop actions an agent may take. Frozen so a future agent
# adapter cannot quietly widen or narrow what the graphical surface offers: any
# change here is a change to what every published graphical result means.
DESKTOP_ACTION_CATALOG = frozenset(
    {
        "click",
        "cursor_position",
        "drag",
        "get_screen_size",
        "hold_key",
        "key",
        "key_down",
        "key_up",
        "mouse_down",
        "mouse_move",
        "mouse_up",
        "screenshot",
        "scroll",
        "type",
    }
)


from .session_quiescence import SessionQuiescenceMixin  # noqa: E402

class LifeWorldCuaEnvironment(SessionQuiescenceMixin, BaseEnvironment):
    """A native computer on a trusted carrier, paired with an isolated Engine."""

    carrier_kind = "local"

    async def start(self, force_build: bool) -> None:
        if not self.persistent_workspace:
            # Evaluation dependencies are required before leasing benchmark
            # resources. Personal computers do not select or score artifacts.
            from importlib import import_module

            import_module("harbor.environments.lifeworld.trajectory_export")
            try:
                require_pdf_extractors()
            except ArtifactSnapshotError as error:
                raise EvaluatorFaultError(
                    str(error),
                    code="controller_dependency_missing",
                    phase="environment_setup",
                    retryable=False,
                ) from error

        async def carrier_ready():
            await self._setup_stage(
                self.carrier_kind, self._host_carrier.start(force_build)
            )
            from .native_carrier import NativeCarrier

            self._native_carrier = NativeCarrier(self)
            await self._setup_stage("bundle", self._native_carrier.provision())

        async def world_ready():
            await self._setup_stage("world", self._engine.start())
            if self._runtime_ingress is not None:
                await asyncio.to_thread(self._runtime_ingress.bind_engine)
            self._engine_watch_active = True

        try:
            if self._runtime_ingress is not None:
                await asyncio.to_thread(self._runtime_ingress.prepare)
            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(carrier_ready())
                    group.create_task(world_ready())
            except BaseExceptionGroup as error:
                # Preserve a single owned failure's classification, while the
                # TaskGroup has already joined its cancelled sibling.
                if len(error.exceptions) == 1:
                    raise error.exceptions[0]
                raise
            await self._prepare_native_computer()
        except ClassifiedTrialError:
            await self._engine.stop(delete=True)
            raise
        except asyncio.CancelledError:
            await self._engine.stop(delete=True)
            raise
        except Exception as error:
            await self._engine.stop(delete=True)
            # Trial's generic TimeoutError retry reuses this environment object.
            # A native failure must reach teardown before another lease or World
            # lifetime can replace the current one. Preserve the actual cause.
            raise EvaluatorFaultError(
                f"Native computer initialization failed: {type(error).__name__}: {error}",
                code="native_computer_setup_failed",
                phase="environment_setup",
                # Only a new Trial may retry this failed lifetime. Invalid
                # inputs/dependencies remain permanent; transport/setup faults
                # can acquire a fresh computer after canonical cleanup.
                retryable=not isinstance(
                    error, (ValueError, TypeError, KeyError, ImportError)
                ),
            ) from error

    # The graphical surface is the default, so a partially built environment
    # answers as one. The constructor overrides both from the trial's interface;
    # these exist so reading capabilities never depends on construction order.
    _interface: str = "gui"
    _interfaces: tuple[str, ...] = ("gui",)
    _guest_runtime: GuestRuntime = CuaGuestRuntime()

    @property
    def verifier_requires_uploaded_agent_logs(self) -> bool:
        """LifeWorld verification consumes the canonical host trial directory."""
        return False

    def runtime_capability_catalog(self) -> str:
        return CAPABILITY_CATALOG_SCHEMA_ID

    def runtime_guest_user(self) -> str:
        raw = self._kwargs.get("cua_user")
        if type(raw) is not str:
            raise ValueError("LifeWorld CUA requires an explicit string cua_user")
        return raw

    def runtime_capabilities(self) -> frozenset[str]:
        # User dialogue is a native CUA port independent of product GUI/CLI.
        base = frozenset(
            {
                COMPUTER_SHELL,
                ORDINARY_SLEEP,
                SYNC_ASK_USER,
                NATIVE_USER_INPUT,
                TRAJECTORY_SYNC,
                SHARED_MODEL_SERVICE,
                EXPLICIT_FINAL_MESSAGE,
            }
        )
        capabilities = set(base)
        if "gui" in self._interfaces:
            capabilities.update({COMPUTER_CUA, APP_GUI})
        if "cli" in self._interfaces:
            capabilities.add(APP_MCP)
        for app in getattr(self, "_desktop_apps", ()):
            if app.gui_client.get("kind") in {"native", "web_desktop"}:
                capabilities.add("app.client." + app.gui_client["kind"])
        return frozenset(capabilities)

    @staticmethod
    def type() -> EnvironmentType:
        return EnvironmentType.LIFEWORLD_LOCAL

    @property
    def can_disable_internet(self) -> bool:
        """The native device namespace admits only fixed product/model ports."""
        return True

    @property
    def is_mounted(self) -> bool:
        return False

    @property
    def supports_gpus(self) -> bool:
        # The current UML guest has no GPU passthrough on either provider.
        return False

    def _validate_definition(self):
        if self._os_type != "linux":
            raise NotImplementedError("LifeWorld CUA supports Linux desktops only")

    @property
    def cua(self):
        if self._cua is None:
            raise RuntimeError("native guest CUA is not ready")
        return self._cua

    def resolve_start_timeout_sec(self, default_timeout_sec):
        return self._host_carrier.resolve_start_timeout_sec(default_timeout_sec)

    @property
    def persistent_workspace(self):
        return (
            getattr(self, "_kwargs", {}).get("native_lifecycle", "evaluation")
            == "workspace"
        )

    def __init__(self, *args: Any, **kwargs: Any):
        self._kwargs = dict(kwargs)
        if kwargs.get("native_lifecycle", "evaluation") not in {
            "evaluation",
            "workspace",
        }:
            raise ValueError("unsupported native lifecycle")
        self._os_type = str(kwargs.get("os_type", "linux"))
        self._cua_user = str(kwargs.get("cua_user", "user"))
        self._shell = str(kwargs.get("shell", "bash"))
        self.shell_dialect = vm_shell.for_os(
            self._os_type, shell=self._shell, cua_user=self._cua_user
        )
        self._default_exec_timeout_sec = int(
            kwargs.get("default_exec_timeout_sec", 3600)
        )
        self._trajectory_request_timeout_sec = kwargs.get(
            "agent_trajectory_timeout_sec", _TRAJECTORY_REQUEST_TIMEOUT_SEC
        )
        if (
            type(self._trajectory_request_timeout_sec) is not int
            or not 1 <= self._trajectory_request_timeout_sec <= 600
        ):
            raise ValueError(
                "agent_trajectory_timeout_sec must be an integer in 1..600"
            )
        super().__init__(*args, **kwargs)
        self.envs = dict(self._persistent_env)
        retired = {
            "guest_hidden_paths",
            "guest_private_egress_allowlist",
            "guest_allow_internet",
        }.intersection(self._kwargs)
        retired.update(key for key in self._kwargs if key.startswith("clock_"))
        if retired:
            raise ValueError(
                "obsolete guest runtime options: " + ", ".join(sorted(retired))
            )
        self._assistant_server_port = self._kwargs.get("assistant_server_port")
        if self._assistant_server_port is not None and (
            type(self._assistant_server_port) is not int
            or self._assistant_server_port != 18431
        ):
            raise ValueError("unsupported private assistant server port")
        if self._os_type != "linux":
            raise NotImplementedError("LifeWorld CUA supports Linux desktops only")

        self._require_desktop = as_bool(self._kwargs.get("require_desktop"), True)
        # Which product surface this trial runs. Selected once here rather than
        # branched at each lifecycle step, so the two surfaces cannot diverge by
        # one of them quietly gaining a step the other lacks.
        if "interface" in self._kwargs or "engine_interface" in self._kwargs:
            raise ValueError(
                "LifeWorld interface selection belongs to Task apps[].interfaces"
            )
        from .runtime_capabilities import _app_interfaces

        manifest_filename = (
            "workspace.json" if self.persistent_workspace else "task.json"
        )
        task_projection = json.loads(
            (self.environment_dir / "lifeworld-engine" / manifest_filename).read_text(
                encoding="utf-8"
            )
        )
        self._app_interfaces = _app_interfaces(task_projection.get("app_interfaces"))
        controller = json.loads(
            (self.environment_dir.parent / _CONTROLLER_RUNTIME_FILENAME).read_text()
        )
        self._world_deadline_at = controller["agent_runtime"]["world_deadline_at"]
        # I-17: absent in historical builds, which keep the [DONE] marker.
        self._task_completion = controller["agent_runtime"].get("completion")
        from .native_software import validate_requirements

        self._native_software = validate_requirements(
            controller.get("native_software", [])
        )
        self._interfaces = tuple(
            name
            for name in ("gui", "cli")
            if any(name in choices for choices in self._app_interfaces.values())
        )
        self._interface = self._interfaces[0] if len(self._interfaces) == 1 else "mixed"
        self._require_desktop = "gui" in self._interfaces
        self._guest_runtime = guest_runtime_for(self._interface)
        self._app_bridge_command = str(
            self._kwargs.get("app_bridge_command") or "/usr/local/bin/app-connector"
        )
        self._cua_bridge_command = str(
            self._kwargs.get("cua_bridge_command")
            or "/usr/local/bin/xdg-desktop-bridge"
        )
        self._browser_command = _argv(
            self._kwargs.get("browser_command"),
            name="browser_command",
            default=["chromium", "--no-first-run", "{url}"],
        )
        self._guest_agent_log_dir = str(
            self._kwargs.get("guest_agent_log_dir")
            or f"/home/{self._cua_user}/.config/Claude/logs"
        )
        if not self._guest_agent_log_dir.startswith("/"):
            raise ValueError("guest_agent_log_dir must be an absolute path")
        self._native = None
        self._native_carrier = None
        from .service_ingress import RuntimeIngress

        self._runtime_ingress = RuntimeIngress.configured(self)
        self._cua = None
        self._persona_transfer: NativePersonaTransfer | None = None
        self._file_artifacts: ArtifactSnapshots | None = None
        self._judge_model_service: dict[str, str] | None = None
        self._participant_services: list[dict[str, str]] = []
        self._trajectory_offsets: dict[str, int] = {}
        self._trajectory_deferred: dict[str, int] = {}
        self._trajectory_sync_lock = asyncio.Lock()
        engine_env = resolve_env_vars(dict(self._kwargs.get("engine_env") or {}))
        for key in _ENGINE_ENV_KEYS:
            if key in self.task_env_config.env:
                resolved = resolve_env_vars({key: self.task_env_config.env[key]})
                engine_env.setdefault(key, resolved[key])
        if "LIFEWORLD_LOCALE" not in engine_env:
            authoring_task = self.environment_dir.parent / ".lifeworld-authoring" / "task.json"
            if authoring_task.is_file():
                try:
                    raw_task = json.loads(authoring_task.read_text(encoding="utf-8"))
                    desktop_cfg = raw_task.get("desktop") if isinstance(raw_task, dict) else None
                    declared_locale = (
                        str(desktop_cfg.get("locale") or "").strip()
                        if isinstance(desktop_cfg, dict)
                        else ""
                    )
                    if declared_locale:
                        engine_env["LIFEWORLD_LOCALE"] = declared_locale
                except Exception:
                    pass
        runtime_kwargs = dict(self._kwargs)
        runtime_kwargs["engine_app_interfaces"] = {
            key: list(value) for key, value in self._app_interfaces.items()
        }
        runtime_kwargs["engine_env"] = engine_env
        source_key = (
            "LIFEWORLD_WORKSPACE_SPEC"
            if self.persistent_workspace
            else "LIFEWORLD_TASK_PACKAGE"
        )
        other_key = (
            "LIFEWORLD_TASK_PACKAGE"
            if self.persistent_workspace
            else "LIFEWORLD_WORKSPACE_SPEC"
        )
        if other_key in engine_env:
            raise ValueError("environment input does not match its lifecycle owner")
        task_package_path = engine_env.get(source_key)
        if task_package_path:
            runtime_kwargs["engine_task_files"] = [
                _engine_task_package_relative(task_package_path)
            ]
        desktop_apps_value = self.task_env_config.env.get(_DESKTOP_APPS_ENV_KEY)
        if desktop_apps_value is not None:
            desktop_apps_value = resolve_env_vars(
                {_DESKTOP_APPS_ENV_KEY: desktop_apps_value}
            )[_DESKTOP_APPS_ENV_KEY]
        self._desktop_apps = _desktop_apps(desktop_apps_value)
        self._client_profile_id = os.urandom(16).hex()
        if {app.app_id for app in self._desktop_apps} != set(self._app_interfaces):
            raise ValueError("application directory diverges from Task app_interfaces")
        self._gui_apps = tuple(
            app
            for app in self._desktop_apps
            if "gui" in self._app_interfaces[app.app_id]
        )
        self._cli_apps = tuple(
            app
            for app in self._desktop_apps
            if "cli" in self._app_interfaces[app.app_id]
        )
        self._validate_cua_mcp_config()
        from .backends import resolve_backend

        carrier_spec = str(
            self._kwargs.get("host_carrier") or self.carrier_kind or "local"
        ).strip()
        carrier_cls = resolve_backend(
            "host_carrier",
            carrier_spec,
            builtins={
                "local": lambda: __import__(
                    "harbor.environments.lifeworld.local_carrier",
                    fromlist=["LocalHostCarrier"],
                ).LocalHostCarrier
            },
        )
        self._host_carrier = carrier_cls(self)

        runtime_kwargs["engine_gui_apps"] = [app.app_id for app in self._desktop_apps]
        runtime_kwargs["engine_gui_hosts"] = {
            app.app_id: app.domain for app in self._desktop_apps
        }

        self._scrub_agent_environment()
        runtime_config = EngineRuntimeConfig.from_kwargs(runtime_kwargs)
        # Check selected data before acquiring a desktop. build_pod checks again
        # before mounting to catch changes during provisioning.
        from .dataset_mount import prepare_dataset_mount

        prepare_dataset_mount(
            self.environment_dir,
            runtime_config.engine_env.get(source_key),
            runtime_config.dataset_mount,
            manifest_filename=manifest_filename,
        )
        engine_backend = str(self._kwargs.get("engine_backend") or "docker").strip()
        engine_arguments = dict(
            session_id=self.session_id,
            environment_dir=self.environment_dir,
            config=runtime_config,
            logger=self.logger,
            artifact_staging_dir=self.trial_paths.trial_dir / "engine-artifact-staging",
        )
        if engine_backend == "docker":
            # Single-machine backend: Engine + gateway as local Docker containers.
            from .docker_engine_runtime import DockerEngineRuntime

            self._engine = DockerEngineRuntime(
                docker=str(self._kwargs.get("engine_docker_bin") or "docker"),
                publish_host=str(
                    self._kwargs.get("engine_docker_publish_host") or "127.0.0.1"
                ),
                **engine_arguments,
            )
        else:
            engine_cls = resolve_backend("engine_backend", engine_backend)
            self._engine = engine_cls(**engine_arguments)
        self._engine_watch_active = False
        self._engine_identity_failure: WorldEngineFaultError | None = None
        self._artifacts_collected = False
        self._collected_engine_artifacts: dict[str, Path] | None = None
        self._evidence_high_water: dict[str, Path] | None = None
        self._agent_terminal_action: str | None = None
        self._desktop_recording_config = DesktopRecordingConfig.from_value(
            self._kwargs.get("desktop_recording")
        )
        self._desktop_recorder: DesktopRecordingController | None = None
        # Additional resolved model services, keyed by the logical profile name a
        # Task may put on an actor. Controller configuration only: a Task states
        # a name, never an endpoint or a credential.
        self._actor_model_profiles: dict[str, dict[str, str]] = {
            str(name): dict(config)
            for name, config in (self._kwargs.get("actor_model_profiles") or {}).items()
        }

    def _actor_model_env(self, prefix: str, value: dict[str, str]) -> dict[str, str]:
        """Render one resolved model service under one profile's prefix.

        This becomes an env var read inside the Engine container, not the
        controller. In Kubernetes the Actor and the model gateway share one
        Pod network namespace, so a loopback base_url is correct there. The
        single-machine Docker backend puts the Engine in its own bridge
        network -- its loopback is the container's own, not the Docker
        host's -- while the model gateway is a bare process on the host
        (run_local_trial.sh). Rewrite the loopback host to
        host.docker.internal (resolved via docker_engine_runtime.py's
        --add-host=host.docker.internal:host-gateway) so the Actor's
        requests actually reach it instead of connection-refusing forever.
        """
        base_url = value["base_url"]
        from harbor.environments.lifeworld.docker_engine_runtime import (
            DockerEngineRuntime,
        )

        if isinstance(self._engine, DockerEngineRuntime):
            from urllib.parse import urlsplit, urlunsplit

            parsed = urlsplit(base_url)
            if parsed.hostname in {"127.0.0.1", "localhost"}:
                netloc = "host.docker.internal" + (
                    f":{parsed.port}" if parsed.port else ""
                )
                base_url = urlunsplit(parsed._replace(netloc=netloc))
        env = {
            f"{prefix}_PROTOCOL": value["protocol"],
            f"{prefix}_BASE_URL": base_url,
            f"{prefix}_MODEL": value["model"],
            f"{prefix}_API_KEY": value.get("api_key", ""),
        }
        if value.get("auth_token"):
            env[f"{prefix}_AUTH_TOKEN"] = value["auth_token"]
        return env

    @staticmethod
    def _validated_model_service(value: Any, *, label: str) -> dict[str, str]:
        if not isinstance(value, dict) or not value:
            raise ValueError(f"{label} exposes no reusable model service")
        required = {"protocol", "base_url", "model"}
        missing = sorted(required - set(value))
        if missing or any(
            not isinstance(value.get(key), str) or not value[key].strip()
            for key in required
        ):
            raise ValueError(
                f"incomplete {label} model service config: protocol, base_url and model are required"
            )
        if value["protocol"] not in {"anthropic", "openai", "responses"}:
            raise ValueError(f"unsupported {label} model protocol: {value['protocol']}")
        return {str(key): str(row) for key, row in value.items()}

    def bind_world_model_services(self) -> None:
        """Bind Actor and Judge independently of the evaluated Agent.

        These are controller-owned gateway profiles. The gateway signs distinct
        role credentials; content packages never supply endpoints or secrets.
        """
        if "default" in self._actor_model_profiles:
            raise ValueError(
                "default Actor uses actor_model_service, not actor_model_profiles"
            )
        actor = self._validated_model_service(
            self._kwargs.get("actor_model_service"), label="actor"
        )
        judge = (
            None
            if self.persistent_workspace
            else self._validated_model_service(
                self._kwargs.get("judge_model_service"), label="judge"
            )
        )
        from harbor.environments.lifeworld.model_gateway import principal_service

        interface = self._interface
        self._judge_model_service = (
            None
            if judge is None or self._kwargs.get("evaluation_mode") == "human"
            else principal_service(
                judge, trial=self.session_id, role="judge", interface=interface
            )
        )
        self._participant_services = []
        from lifeworld.model_service.human_participant import configuration_path

        if self._kwargs.get("user_mode", "simulator") == "human":
            from lifeworld.model_service.dump import write_json

            write_json(
                configuration_path(
                    Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"]), self.session_id
                ),
                {"user_mode": "human"},
            )

        def actor_profile(config, profile):
            service = principal_service(
                config,
                trial=self.session_id,
                role="actor:" + profile,
                interface=interface,
            )
            self._participant_services.append(service)
            return self._actor_model_env(
                _actor_model_profile_env_prefix(profile), service
            )

        actor_env = actor_profile(actor, "default")
        for profile, config in sorted(self._actor_model_profiles.items()):
            actor_env.update(
                actor_profile(
                    self._validated_model_service(
                        config, label=f"actor model profile {profile!r}"
                    ),
                    profile,
                )
            )
        self._engine.config = replace(
            self._engine.config,
            engine_env={
                **self._engine.config.engine_env,
                **actor_env,
                "LIFEWORLD_USER_MODE": self._kwargs.get("user_mode", "simulator"),
            },
        )

    def execution_health_checks(self) -> tuple[HealthCheck, ...]:
        checks = (self._require_world_runtime,)
        return (
            (*checks, self._require_native_runtime, self._require_desktop_runtime)
            if self._gui_apps
            else checks
        )

    def execution_wall_timeout_sec(self) -> float | None:
        # Agent execution is bounded by the admitted Trial configuration.
        # Carrier lifetime/TTL is validated independently, never a silent cap.
        return None

    async def execution_termination(self, *, fresh=False) -> dict | None:
        if self._native is None or self._world_deadline_at is None:
            return None
        status = (
            await self._native.status(fresh=True)
            if fresh
            else await self._native.status()
        )
        if "termination" not in status:
            raise WorldEngineFaultError(
                "Native deadline receipt is missing", code="native_deadline_invalid"
            )
        receipt = status.get("termination")
        if receipt is None:
            return None
        expected = (
            int(datetime.fromisoformat(self._world_deadline_at).timestamp())
            * 1_000_000_000
        )
        if (
            type(receipt) is not dict
            or set(receipt) != {"reason", "world_time_ns", "relative_ns"}
            or receipt["reason"] != "world_deadline"
            or type(receipt["world_time_ns"]) is not int
            or type(receipt["relative_ns"]) is not int
            or receipt["relative_ns"] <= 0
            or receipt["world_time_ns"] != expected
            or type(status.get("epoch_ns")) is not int
            or status["epoch_ns"] + receipt["relative_ns"] != expected
        ):
            raise WorldEngineFaultError(
                "Native deadline receipt is invalid", code="native_deadline_invalid"
            )
        return receipt

    async def agent_execution_termination(self) -> dict | None:
        """Return the durable native completion fence, when one was accepted."""
        action = self._agent_terminal_action
        if action not in {"DONE", "FAIL"}:
            return None
        settled = self.quiescence_settlement()
        return {
            "reason": "agent_terminal",
            "action": action,
            **(
                {"settlement_reason": settled["settlement_reason"]}
                if settled is not None
                else {}
            ),
        }

    async def _require_desktop_runtime(self) -> None:
        from .native_desktop_health import require_desktop_runtime

        if await self.execution_termination() is not None:
            return
        try:
            await asyncio.to_thread(require_desktop_runtime, self.trial_paths.agent_dir)
        except WorldEngineFaultError as fault:
            # Read-only evidence must be captured before fail-stop retirement.
            # Never repeat an input or change time eligibility to diagnose it.
            diagnostic = {"observed_at": datetime.now(UTC).isoformat()}
            try:
                async with asyncio.timeout(2):
                    native = getattr(self, "_native", None)
                    if native is None:
                        raise RuntimeError("native desktop is not attached")
                    diagnostic["native_status"] = await native.status()
            except Exception as error:
                diagnostic["diagnostic_error"] = (
                    type(error).__name__ + ": " + str(error)
                )
            try:
                await asyncio.to_thread(
                    _atomic_write_json,
                    self.trial_paths.trial_dir / "native-desktop-failure.json",
                    diagnostic,
                )
            except Exception as diagnostic_error:
                fault.add_note(
                    "Cannot persist native desktop failure evidence: "
                    + type(diagnostic_error).__name__
                )
            raise

    async def _require_native_runtime(self) -> None:
        if self._native is None:
            raise RuntimeError("native desktop is not attached")
        # NativeGuestClient shares the Nex carrier's exact-resource loss check
        # with ordinary RPCs. A status monitor therefore cannot race a tool's
        # 404 and replace the first confirmed carrier incident with log errors.
        status = await self._native.status()
        if "state" not in status:
            raise WorldEngineFaultError(
                "Native runtime health receipt is missing",
                code="native_runtime_health_invalid",
            )
        # The controller's screenshot worker is an optional observer. Its
        # failure does not establish that the agent's OS or MCP service failed.
        if status["state"] != "ready":
            raise WorldEngineFaultError(
                "Native runtime is unavailable: "
                + str(status.get("failure", status["state"])),
                code="native_runtime_unavailable",
                phase="agent_execution",
            )
        await self._capture_native_clock(status)
        epoch, current = status.get("epoch_ns"), status.get("now_ns")
        if type(epoch) is int and type(current) is int:
            await self._audit_native_schedule_time(epoch + current)
        try:
            keepalive = getattr(self._host_carrier, "keepalive", None)
            if callable(keepalive):
                await keepalive()
        except WorldEngineFaultError:
            raise
        except Exception as error:
            # This is an activity touch, not the authority for ownership or
            # guest health. A transient failure is retried by the next check.
            self.logger.warning(
                "Nex task keepalive failed during execution: %s",
                type(error).__name__,
            )

    async def _require_world_runtime(self) -> None:
        # This endpoint only observes sticky health; it neither advances time
        # nor performs business operations. A missing transport receipt is not
        # itself a World incident. Require a real response within a bounded
        # number of observations, keeping actual unhealthy payloads fail-fast.
        for attempt in range(_WORLD_HEALTH_ATTEMPTS):
            try:
                payload = await self._engine.request_privileged(
                    "GET",
                    "/runtime-health",
                    timeout_sec=_WORLD_HEALTH_TIMEOUT_SEC,
                )
                break
            except WorldEngineFaultError as error:
                # Only a delivered health payload is a verdict. A transport
                # timeout or a Kubernetes exec handshake 5xx (R191: API server
                # overloaded) says nothing about the World; never end the Trial.
                if not _health_transport_unavailable(error):
                    raise
                self.logger.warning(
                    "World health observation transport unavailable (%s/%s); "
                    "rechecking the read-only health endpoint",
                    attempt + 1,
                    _WORLD_HEALTH_ATTEMPTS,
                )
                await asyncio.sleep(_WORLD_HEALTH_RETRY_DELAY_SEC)
        else:
            # A missing transport receipt is not a health verdict. The agent
            # may already be complete and verification may still be running;
            # let the next monitor cycle retry instead of cancelling it.
            self.logger.warning(
                "World health observation transport was unavailable after %s "
                "attempts; deferring the observation",
                _WORLD_HEALTH_ATTEMPTS,
            )
            return
        if (
            set(payload) != {"ok", "incident", "actors", "components"}
            or type(payload["ok"]) is not bool
        ):
            raise WorldEngineFaultError(
                "World runtime health response violates its contract",
                code="world_runtime_health_invalid",
                retryable=False,
            )
        incident = payload["incident"]
        actors = payload["actors"]
        if actors is not None and not isinstance(actors, dict):
            raise EvidenceFaultError(
                "World runtime health response has invalid actor evidence",
                code="world_runtime_health_invalid",
                phase="actor_inference",
            )
        errors: list[Exception] = (
            [
                ClassifiedTrialError(failure)
                for failure in actor_execution_failures(actors)
            ]
            if actors is not None
            else []
        )
        errors.extend(
            ClassifiedTrialError(failure)
            for failure in component_execution_failures(payload["components"])
        )
        if incident is not None and (
            isinstance(incident, dict)
            and set(incident) == {"incident_id", "code", "phase", "message"}
            and all(isinstance(value, str) for value in incident.values())
        ):
            errors.append(
                WorldEngineFaultError(
                    "World runtime failed: " + json.dumps(incident, ensure_ascii=False),
                    code="world_runtime_faulted",
                    phase="agent_execution",
                    retryable=False,
                )
            )
        elif incident is not None:
            raise WorldEngineFaultError(
                "World runtime health response has invalid incident state",
                code="world_runtime_health_invalid",
                retryable=False,
            )
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("World and Actor execution faults", errors)
        if payload["ok"] != (not errors):
            raise WorldEngineFaultError(
                "World runtime health response has inconsistent incident state",
                code="world_runtime_health_invalid",
                retryable=False,
            )

    async def record_agent_termination(self, action):
        if action not in {"DONE", "FAIL"}:
            raise ValueError("LifeWorld requires a native agent termination receipt")
        _atomic_write_json(
            self.trial_paths.agent_dir / "agent-termination.json",
            {
                "action": action,
                "source": "agent",
                "recorded_at": datetime.now(UTC).isoformat(),
            },
        )
        self._agent_terminal_action = action

    async def record_agent_termination_with_message(self, action, message):
        """Commit a terminal action and its final delivery as one sync boundary.

        Native adapters call this before returning a completed turn.  Keeping
        the receipt and the immutable final-message file in the same
        controller coroutine prevents the world deadline watcher from
        cancelling the agent between those two writes.
        """
        if action not in {"DONE", "FAIL"}:
            raise ValueError("LifeWorld requires a native agent termination receipt")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("terminal native delivery must be non-empty text")
        await self.record_agent_termination(action)
        deliver_agent_final_message(
            self.trial_paths.agent_dir / "agent-final-message.jsonl", message
        )

    async def record_native_session_shutdown(self, session_id, *, joined):
        """Bind intentional model cancellation to a committed native terminal."""
        action = self._agent_terminal_action
        if (
            action not in {"DONE", "FAIL"}
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise ValueError("native shutdown requires an owned terminal session")
        path = self.trial_paths.trial_dir / "native-session-termination.json"
        if not joined:
            if path.exists():
                raise ValueError("native shutdown has already been requested")
            receipt = {
                "trial": self.session_id,
                "principal": "agent",
                "reason": "agent_terminal",
                "action": action,
                "session_id": session_id,
                "requested_at": datetime.now(UTC).timestamp(),
                "controller_joined_at": None,
            }
        else:
            receipt = json.loads(path.read_text())
            if (
                receipt.get("trial") != self.session_id
                or receipt.get("action") != action
                or receipt.get("session_id") != session_id
                or receipt.get("controller_joined_at") is not None
            ):
                raise ValueError("native shutdown receipt changed ownership")
            receipt["controller_joined_at"] = datetime.now(UTC).timestamp()
        _atomic_write_json(path, receipt)

    async def _request_user_interaction(self, path, message, *, timeout_sec):
        """Admit actual Actor consumption after transporting native output."""
        from harbor_cua.user_interaction import current_user_request_id

        if self._native is None:
            raise RuntimeError("user interaction requires the native time owner")
        async with self._native.clock.operation("user-interaction:" + uuid4().hex):
            return await self._engine.request_privileged(
                "POST",
                path,
                body={"message": message, "request_id": current_user_request_id()},
                timeout_sec=timeout_sec,
            )

    async def answer_user_question(self, question):
        result = await self._request_user_interaction(
            "/ask_user",
            question,
            timeout_sec=(
                self._kwargs.get("human_wait_timeout_sec", 3600)
                if self._kwargs.get("user_mode") == "human"
                else 180
            ),
        )
        if not isinstance(result.get("reply"), str) or not result["reply"].strip():
            raise RuntimeError("World user backend returned an invalid answer")
        return result["reply"]

    # v3.6 I-21: a native question waits this long for the user's answer, the
    # same fixed window for every harness. The wait is one host operation, so
    # the World clock advances at real-time pace and never jumps across it.
    QUESTION_WINDOW_SEC = 180

    async def ask_user_question(self, question):
        """Ask through a native question tool; the answer, or None after the window."""
        if self._kwargs.get("user_mode") != "simulator":
            return None
        from harbor_cua.user_interaction import current_user_request_id

        if self._native is None:
            raise RuntimeError("user interaction requires the native time owner")
        request_id = current_user_request_id()
        # Native settlement holds the World Engine runtime lock while an Actor
        # turn runs; reasoning models or multi-tool Actor turns can take longer
        # than 30s. Match/exceed QUESTION_WINDOW_SEC (min 180s, same as
        # /phase_delivery) so question polling waits for settlement instead of
        # faulting the trial on a 30s curl timeout.
        rpc_timeout = max(180, int(self.QUESTION_WINDOW_SEC) + 60)
        async with self._native.clock.operation("user-question:" + uuid4().hex):
            receipt = await self._engine.request_privileged(
                "POST",
                "/ask_user_async",
                body={"message": question, "request_id": request_id},
                timeout_sec=rpc_timeout,
            )
            if (
                set(receipt) != {"question_id", "status", "reply"}
                or receipt["status"] not in {"PENDING", "ANSWERED", "IGNORED", "EXPIRED"}
                or not isinstance(receipt["question_id"], str)
                or not receipt["question_id"]
            ):
                raise WorldEngineFaultError(
                    "World user backend returned an invalid question receipt",
                    code="user_question_receipt_invalid",
                    phase="agent_message_delivery",
                )
            question_id = receipt["question_id"]
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.QUESTION_WINDOW_SEC
            delivered_reply = None
            try:
                while True:
                    if receipt["status"] == "ANSWERED":
                        delivered = await self._engine.request_privileged(
                            "POST",
                            "/questions/deliver",
                            body={"question_id": question_id},
                            timeout_sec=rpc_timeout,
                        )
                        reply = delivered.get("reply")
                        if not isinstance(reply, str) or not reply.strip():
                            raise WorldEngineFaultError(
                                "World user backend delivered an empty answer",
                                code="user_question_receipt_invalid",
                                phase="agent_message_delivery",
                            )
                        delivered_reply = reply
                        return reply
                    if receipt["status"] in {"IGNORED", "EXPIRED"}:
                        # The user decided not to answer: still the full window,
                        # as a person who never replies looks the same.
                        pass
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return None
                    await asyncio.sleep(min(5.0, remaining))
                    receipt = await self._engine.request_privileged(
                        "POST",
                        "/questions/status",
                        body={"question_id": question_id},
                        timeout_sec=rpc_timeout,
                    )
            finally:
                if delivered_reply is None:
                    # The tool stopped waiting: a later answer is an ordinary
                    # user message (the Engine held it back until now). Best
                    # effort: never replace the error that ended the wait.
                    try:
                        await asyncio.shield(
                            self._engine.request_privileged(
                                "POST",
                                "/questions/release",
                                body={"question_id": question_id},
                                timeout_sec=rpc_timeout,
                            )
                        )
                    except Exception:
                        self.logger.warning(
                            "Could not release native question %s", question_id,
                            exc_info=True,
                        )

    async def resolve_user_turn(self, message):
        """Let the simulator answer an interim delivery or choose to stay silent."""
        if self._kwargs.get("user_mode") != "simulator":
            raise RuntimeError("interim delivery requires simulator user mode")
        if not isinstance(message, str):
            raise ValueError("interim delivery must be text")
        from harbor_cua.explicit_turn import is_silent_delivery

        if is_silent_delivery(message):
            return None
        result = await self._request_user_interaction(
            "/phase_delivery",
            message,
            timeout_sec=180,
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"reply", "asked_count"}
            or not isinstance(result["reply"], str)
            or type(result["asked_count"]) is not int
            or result["asked_count"] < 0
        ):
            raise WorldEngineFaultError(
                "World returned an invalid phase-delivery receipt",
                code="phase_delivery_receipt_invalid",
                phase="agent_message_delivery",
            )
        reply = result["reply"].strip()
        _append_jsonl(
            self.trial_paths.agent_dir / "phase-deliveries.jsonl",
            {
                "delivery": message,
                "read_state": "REPLIED" if reply else "READ_SILENT",
                "reply": reply or None,
                "asked_count": result["asked_count"],
            },
        )
        return reply or None

    async def fast_forward_idle_world(self):
        """Advance ordinary guest time until cancelled by a native event."""
        log_path = self.trial_paths.agent_dir / "world-idle.jsonl"
        fast_forward_id = f"{os.getpid()}-{time.monotonic_ns()}"
        started_host_ns = time.monotonic_ns()
        previous_host_ns = started_host_ns
        previous_snapshot = None
        reported_overdue = set()

        async def schedule_evidence(now_world_wall_ns=None):
            return await self._audit_native_schedule_time(now_world_wall_ns)

        def report_overdue(evidence, now_world_wall_ns):
            for item in evidence["overdue"]:
                identity = (item.get("schedule_id"), item.get("next_due_world_wall_ns"))
                if identity[0] is None or identity in reported_overdue:
                    continue
                reported_overdue.add(identity)
                _append_jsonl(
                    log_path,
                    {
                        "state": "FAST_FORWARD_SCHEDULE_OVERDUE",
                        "fast_forward_id": fast_forward_id,
                        "host_elapsed_ns": time.monotonic_ns() - started_host_ns,
                        "world_wall_time_ns": now_world_wall_ns,
                        "schedule": item,
                    },
                )

        async def snapshot(timeout_sec=15):
            native = getattr(self, "_native", None)
            if native is None:
                return None
            try:
                status = await asyncio.wait_for(native.status(), timeout=timeout_sec)
            except Exception as error:
                return {
                    "status": "unavailable",
                    "error": f"{type(error).__name__}: {error}",
                }
            if not isinstance(status, dict):
                return {"status": "invalid"}
            clock = status.get("clock")
            return {
                "status": "captured",
                "world_now_ns": status.get("now_ns"),
                "epoch_ns": status.get("epoch_ns"),
                "world_resolution_ns": status.get("world_resolution_ns"),
                "clock": clock if isinstance(clock, dict) else None,
            }

        def progress(
            current,
            *,
            previous=None,
            total_host_elapsed_ns=None,
            host_interval_ns=None,
        ):
            return _fast_forward_progress(
                current,
                start_world_ns=start_world_ns,
                previous=previous,
                total_host_elapsed_ns=total_host_elapsed_ns,
                host_interval_ns=host_interval_ns,
            )

        started = await snapshot(timeout_sec=2)
        start_world_ns = (
            started.get("world_now_ns")
            if isinstance(started, dict) and started.get("status") == "captured"
            else None
        )
        start_world_wall_ns = (
            started.get("epoch_ns") + start_world_ns
            if isinstance(started, dict)
            and type(started.get("epoch_ns")) is int
            and type(start_world_ns) is int
            else None
        )
        native_schedules = await schedule_evidence(start_world_wall_ns)
        _append_jsonl(
            log_path,
            {
                "state": "FAST_FORWARD_STARTED",
                "fast_forward_id": fast_forward_id,
                "host_started_monotonic_ns": started_host_ns,
                "snapshot": progress(started),
                "native_schedules": native_schedules,
            },
        )
        report_overdue(native_schedules, start_world_wall_ns)

        async def diagnostics():
            nonlocal previous_host_ns, previous_snapshot
            while True:
                await asyncio.sleep(15)
                current = await snapshot()
                host_ns = time.monotonic_ns()
                elapsed = host_ns - previous_host_ns
                now_world_wall_ns = (
                    current.get("epoch_ns") + current.get("world_now_ns")
                    if isinstance(current, dict)
                    and type(current.get("epoch_ns")) is int
                    and type(current.get("world_now_ns")) is int
                    else None
                )
                native_schedules = await schedule_evidence(now_world_wall_ns)
                _append_jsonl(
                    log_path,
                    {
                        "state": "FAST_FORWARD_HEARTBEAT",
                        "fast_forward_id": fast_forward_id,
                        "host_elapsed_ns": host_ns - started_host_ns,
                        "host_interval_ns": elapsed,
                        "progress": progress(
                            current,
                            previous=previous_snapshot,
                            total_host_elapsed_ns=host_ns - started_host_ns,
                            host_interval_ns=elapsed,
                        ),
                        "native_schedules": native_schedules,
                    },
                )
                report_overdue(native_schedules, now_world_wall_ns)
                previous_host_ns = host_ns
                previous_snapshot = current

        diagnostic_task = asyncio.create_task(diagnostics())
        try:
            while True:
                result = await self.exec(
                    f"exec sleep {FAST_FORWARD_SLEEP_SECONDS}",
                    user=self.default_user,
                    timeout_sec=FAST_FORWARD_SLEEP_SECONDS,
                    on_started=self.register_quiescence_controller_pid,
                    on_finished=self.unregister_quiescence_controller_pid,
                )
                if result.return_code != 0:
                    raise WorldEngineFaultError(
                        "World fast-forward sleep failed: "
                        + (result.stderr or result.stdout or "unknown guest failure"),
                        code="world_fast_forward_failed",
                        phase="agent_message_delivery",
                    )
                current = await snapshot()
                chunk_host_ns = time.monotonic_ns()
                now_world_wall_ns = (
                    current.get("epoch_ns") + current.get("world_now_ns")
                    if isinstance(current, dict)
                    and type(current.get("epoch_ns")) is int
                    and type(current.get("world_now_ns")) is int
                    else None
                )
                native_schedules = await schedule_evidence(now_world_wall_ns)
                _append_jsonl(
                    log_path,
                    {
                        "state": "FAST_FORWARD_CHUNK_COMPLETED",
                        "fast_forward_id": fast_forward_id,
                        "host_elapsed_ns": chunk_host_ns - started_host_ns,
                        "progress": progress(
                            current,
                            previous=previous_snapshot,
                            total_host_elapsed_ns=chunk_host_ns - started_host_ns,
                            host_interval_ns=chunk_host_ns - previous_host_ns,
                        ),
                        "native_schedules": native_schedules,
                    },
                )
                report_overdue(native_schedules, now_world_wall_ns)
                previous_host_ns, previous_snapshot = chunk_host_ns, current
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            current = await snapshot(timeout_sec=0.5)
            ended_host_ns = time.monotonic_ns()
            now_world_wall_ns = (
                current.get("epoch_ns") + current.get("world_now_ns")
                if isinstance(current, dict)
                and type(current.get("epoch_ns")) is int
                and type(current.get("world_now_ns")) is int
                else None
            )
            native_schedules = await schedule_evidence(now_world_wall_ns)
            _append_jsonl(
                log_path,
                {
                    "state": "FAST_FORWARD_CANCELLED",
                    "fast_forward_id": fast_forward_id,
                    "host_elapsed_ns": ended_host_ns - started_host_ns,
                    "progress": progress(
                        current,
                        previous=previous_snapshot,
                        total_host_elapsed_ns=ended_host_ns - started_host_ns,
                        host_interval_ns=ended_host_ns - previous_host_ns,
                    ),
                    "native_schedules": native_schedules,
                },
            )
            report_overdue(native_schedules, now_world_wall_ns)
            raise
        except BaseException as error:
            current = await snapshot(timeout_sec=0.5)
            now_world_wall_ns = (
                current.get("epoch_ns") + current.get("world_now_ns")
                if isinstance(current, dict)
                and type(current.get("epoch_ns")) is int
                and type(current.get("world_now_ns")) is int
                else None
            )
            native_schedules = await schedule_evidence(now_world_wall_ns)
            _append_jsonl(
                log_path,
                {
                    "state": "FAST_FORWARD_FAILED",
                    "fast_forward_id": fast_forward_id,
                    "host_elapsed_ns": time.monotonic_ns() - started_host_ns,
                    "error": f"{type(error).__name__}: {error}",
                    "progress": progress(current),
                    "native_schedules": native_schedules,
                },
            )
            report_overdue(native_schedules, now_world_wall_ns)
            raise
        finally:
            diagnostic_task.cancel()
            await asyncio.gather(diagnostic_task, return_exceptions=True)

    async def _audit_native_schedule_time(self, world_now_ns, *, final=False):
        from harbor_cua.native_schedule_state import NativeScheduleObserver
        from harbor.utils.evidence_executor import clock_io

        observer = getattr(self, "_native_schedule_observer", None)
        if observer is None:
            observer = self._native_schedule_observer = NativeScheduleObserver(
                self.trial_paths.agent_dir / "native-scheduled-tasks.jsonl",
                self.trial_paths.agent_dir / "native-wakeup-audit.jsonl",
            )
        if final:
            return await clock_io(lambda: observer.observe(world_now_ns, final=True))
        return await clock_io(observer.observe, world_now_ns)

    def native_world_epoch_ns(self):
        native = getattr(self, "_native", None)
        clock = getattr(native, "clock", None)
        epoch_ns = getattr(clock, "epoch_ns", None)
        return epoch_ns if type(epoch_ns) is int else None

    def native_world_timezone(self):
        engine = getattr(self, "_engine", None)
        config = getattr(engine, "config", None)
        timezone = getattr(config, "timezone", None)
        return timezone if isinstance(timezone, str) and timezone else "UTC"

    def native_world_locale(self):
        engine = getattr(self, "_engine", None)
        config = getattr(engine, "config", None)
        locale = getattr(config, "locale", None)
        return locale if isinstance(locale, str) and locale else "zh_CN.UTF-8"

    async def pending_user_messages(self, after_sequence):
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("native user message cursor must be a nonnegative integer")
        # This endpoint is a pure read. A fresh request may succeed when the
        # Kubernetes exec stream for an otherwise healthy Engine loses its
        # completion marker under load. Never replay a mutation this way.
        payload = None
        failure = None
        for attempt in range(12):
            try:
                payload = await self._engine.request_privileged(
                    "GET",
                    f"/user_messages?after_sequence={after_sequence}",
                    timeout_sec=15,
                )
                break
            except WorldEngineFaultError as error:
                cause = error.__cause__
                transient = isinstance(cause, TimeoutError) or any(
                    marker in str(error)
                    for marker in (
                        "completion marker",
                        "stream closed without completion marker",
                    )
                )
                if not transient or attempt == 11:
                    raise
                failure = error
                self.logger.warning(
                    "native user message poll transport failed (%d/12), retrying: %s",
                    attempt + 1,
                    error,
                )
                await asyncio.sleep(0.2 * (2 ** min(attempt, 4)))
        if payload is None:
            assert failure is not None
            raise failure
        if (
            set(payload) != {"messages", "world_time"}
            or not isinstance(payload["messages"], list)
            or not all(isinstance(row, dict) for row in payload["messages"])
            or not isinstance(payload["world_time"], str)
        ):
            raise WorldEngineFaultError(
                "native user message source returned an invalid response",
                code="user_message_schema_invalid",
                phase="agent_message_delivery",
            )
        return payload["messages"]

    async def acknowledge_native_user_message(self, message_id, receipt):
        payload = await self._engine.request_privileged(
            "POST",
            "/user_messages/accept",
            body={"message_id": message_id, "receipt": receipt},
        )
        if (
            set(payload) != {"accepted", "message_id", "receipt"}
            or type(payload["accepted"]) is not bool
            or payload["message_id"] != message_id
            or payload["receipt"] != receipt
        ):
            raise WorldEngineFaultError(
                "native user message acceptance returned an invalid receipt",
                code="user_message_receipt_invalid",
                phase="agent_message_delivery",
            )
        return payload["accepted"]

    async def sync_agent_trajectory(self, agent_dir: Path) -> int:
        """Stream only agent-observable, non-thinking events to actor context."""
        async with self._trajectory_sync_lock:
            return await self._sync_agent_trajectory_unlocked(agent_dir)

    async def _sync_agent_trajectory_unlocked(
        self, agent_dir: Path, *, deadline: float | None = None
    ) -> int:
        path = agent_dir / EVENTS_FILENAME
        if not self._engine.started:
            return 0
        key = await asyncio.to_thread(
            lambda: str(path.resolve()) if path.is_file() else None
        )
        if key is None:
            return 0
        offset = self._trajectory_offsets.get(key, 0)

        def read_projected():
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read()
            events: list[dict[str, Any]] = []
            ends: list[int] = []
            cursor = offset
            for raw_line in data.splitlines(keepends=True):
                if not raw_line.endswith(b"\n"):
                    break
                cursor += len(raw_line)
                try:
                    row = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ValueError(
                        f"agent trajectory contains malformed complete JSONL at byte {cursor}"
                    ) from error
                event = validate_event(row)
                events.append({**event, "data": project(event["data"])})
                ends.append(cursor)
            return events, ends, cursor, _trajectory_event_batches(events)

        events, ends, cursor, batches = await asyncio.to_thread(read_projected)
        self._trajectory_deferred.pop(key, None)
        if not events:
            self._trajectory_offsets[key] = cursor
            return 0
        accepted = 0
        published = 0
        for batch in batches:
            timeout = self._trajectory_request_timeout_sec
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WorldEngineFaultError(
                        "final agent observation publication exceeded its bounded drain budget",
                        code="agent_trajectory_not_committed",
                        phase="agent_trajectory_sync",
                    )
                timeout = min(timeout, remaining)
            try:
                payload = await self._engine.request_privileged(
                    "POST", "/agent-trajectory", {"events": batch}, timeout_sec=timeout
                )
            except (WorldEngineFaultError, TimeoutError) as error:
                # During live execution (deadline is None), a transient privileged
                # transport glitch should not immediately kill a healthy trial:
                # keep the cursor at the last committed offset so the next sync
                # retries idempotently. Final drain (deadline is not None) stays
                # strictly fail-closed.
                if deadline is None:
                    self.logger.warning(
                        "Transient /agent-trajectory sync error; deferring %d events for retry: %s",
                        len(events) - published,
                        error,
                    )
                    self._trajectory_deferred[key] = len(events) - published
                    break
                raise
            deferred = payload.get("deferred")
            if (
                type(payload.get("accepted")) is not int
                or type(deferred) is not int
                or not 0 <= deferred <= len(batch)
            ):
                raise WorldEngineFaultError(
                    "agent trajectory ingress returned an invalid receipt",
                    code="agent_trajectory_receipt_invalid",
                    phase="agent_trajectory_sync",
                )
            accepted += payload["accepted"]
            published += len(batch) - deferred
            if published:
                self._trajectory_offsets[key] = ends[published - 1]
            if deferred:
                # The World has not yet committed the cut these observations
                # belong to; they stay in the journal and are sent again.
                self._trajectory_deferred[key] = len(events) - published
                break
        else:
            self._trajectory_offsets[key] = cursor
        return accepted

    async def drain_agent_trajectory(self, agent_dir: Path) -> int:
        """Publish every complete observation, waiting for the World to commit it."""
        deadline = time.monotonic() + _TRAJECTORY_DRAIN_TIMEOUT_SEC
        accepted = 0
        async with self._trajectory_sync_lock:
            while True:
                accepted += await self._sync_agent_trajectory_unlocked(
                    agent_dir, deadline=deadline
                )
                if not self._trajectory_deferred:
                    return accepted
                if time.monotonic() >= deadline:
                    raise WorldEngineFaultError(
                        "the World did not commit the cut of "
                        f"{sum(self._trajectory_deferred.values())} final agent "
                        f"observations within {_TRAJECTORY_DRAIN_TIMEOUT_SEC:g} seconds",
                        code="agent_trajectory_not_committed",
                        phase="agent_trajectory_sync",
                    )
                await asyncio.sleep(_TRAJECTORY_DRAIN_POLL_SEC)

    def _scrub_agent_environment(self) -> None:
        for key in tuple(self._persistent_env):
            if key.startswith(_AGENT_ENV_PREFIXES):
                self._persistent_env.pop(key, None)
        self.envs = dict(self._persistent_env)

    def runtime_metadata(self) -> dict[str, str]:
        metadata = self._host_carrier.runtime_metadata()
        metadata.update(
            {
                "lifeworld_engine_pod": self._engine.name,
                "lifeworld_engine_namespace": self._engine.config.namespace,
            }
        )
        if self._engine.public_base_url:
            metadata["lifeworld_app_gateway"] = self._engine.public_base_url
        return metadata

    def evaluator_runtime_user(self) -> str | int:
        return "user"

    async def _probe_ready(self) -> tuple[bool, str]:
        if await self.cua.status() is None:
            return False, "native guest CUA did not answer"
        return True, ""

    async def _setup_stage(self, name, operation):
        started = datetime.now(UTC).isoformat()
        began = time.monotonic()
        status = "failed"
        try:
            result = await operation
            status = "complete"
            return result
        finally:
            paths = getattr(self, "trial_paths", None)
            if paths is not None:
                path = paths.trial_dir / "native-setup-timing.jsonl"
                with path.open("a") as stream:
                    stream.write(
                        json.dumps(
                            {
                                "phase": name,
                                "started_at": started,
                                "host_seconds": time.monotonic() - began,
                                "status": status,
                                **(
                                    {
                                        "bundle_source": self._native_carrier.bundle_source
                                    }
                                    if name == "bundle"
                                    and getattr(self, "_native_carrier", None)
                                    is not None
                                    else {}
                                ),
                            }
                        )
                        + "\n"
                    )

    async def before_agent(self) -> None:
        if self._native is None or self._native_carrier is None:
            raise RuntimeError("native computer must start before harness setup")
        if not self._surface_presented:
            raise RuntimeError("native product surface was not prepared")

    async def preparation_failed(self, error: BaseException) -> None:
        """Lifecycle extension: fix the first failure before teardown starts."""

    async def _prepare_native_computer(self) -> None:
        if self._native_carrier is None:
            raise RuntimeError("native carrier has not been provisioned")
        self._surface_presented = False
        try:
            self._native, self._cua = await self._setup_stage(
                "native_boot", self._native_carrier.start()
            )
            self._persona_transfer = NativePersonaTransfer(self)
            await self._setup_stage("products", self._configure_native_products())
            await self._setup_stage("gateway", self._assert_gateway_with_retry())
            await self._guest_runtime.prepare_product_surface(self)

            files_ready = asyncio.Event()

            async def files():
                await self._setup_stage(
                    "overlay_files", self._materialize_agent_filesystem()
                )
                await self._setup_stage("file_baseline", self._prepare_file_artifacts())
                files_ready.set()

            async def surface():
                await self._assert_unprivileged_guest()
                await self._guest_runtime.assert_surface_ready(self)
                # Browser prewarm must not race an authored History/Bookmarks
                # overlay. TaskGroup cancels this waiter if materialization fails.
                await files_ready.wait()
                await self._guest_runtime.present_to_agent(self)

            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(self._setup_stage("persona_files", files()))
                    group.create_task(self._setup_stage("desktop_ready", surface()))
            except BaseExceptionGroup as error:
                if len(error.exceptions) == 1:
                    raise error.exceptions[0]
                raise
            self._surface_presented = True
        except BaseException as error:
            try:
                await self.preparation_failed(error)
            except Exception as callback_error:
                error.add_note(
                    "Preparation failure callback: " + type(callback_error).__name__
                )
            from .setup_diagnostics import capture_setup_failure

            try:
                await capture_setup_failure(self, error)
            except Exception as diagnostic_error:
                error.add_note(
                    "Setup evidence capture failed: " + type(diagnostic_error).__name__
                )
            for cleanup in (
                self._native_carrier.close,
                lambda: self._engine.stop(delete=True),
            ):
                try:
                    await cleanup()
                except Exception as cleanup_error:
                    error.add_note(
                        "Setup cleanup failed: " + type(cleanup_error).__name__
                    )
            raise

    def _guest_hostname(self) -> str:
        """`<given-name>-laptop`, from the persona the computer belongs to.

        Requires a native guest bundle whose init registers a hostname-
        independent (FamilyWild) X11 cookie, native-r198 or later: renaming
        the machine at product setup broke every X client under the
        hostname-keyed cookie of r197 (R197b).
        """
        from .guest_identity import personal_hostname

        return personal_hostname(
            getattr(self, "_persona_display_name", None),
            seed=str(getattr(self, "_client_profile_id", "") or ""),
        )

    async def _configure_native_products(self):
        if self._native is None:
            raise RuntimeError("native guest has not been attached")
        from .client_delivery import desktop_bridge_ports

        ports = desktop_bridge_ports(self._gui_apps)
        clients = []
        for app in self._gui_apps:
            if app.gui_client.get("kind") not in {"native", "web_desktop"}:
                continue
            delivery = await self._engine.request_privileged(
                "POST",
                "/client-installation",
                {"app_id": app.app_id, "gui_client": app.gui_client},
            )
            if delivery.get("gui_client") != app.gui_client:
                raise RuntimeError("native product installation differs from the Task")
            clients.append(
                {
                    "app_id": app.app_id,
                    "name": app.name,
                    "user": "user",
                    "profile_id": self._client_profile_id,
                    "delivery": delivery,
                    "bridge_port": ports.get(app.app_id),
                }
            )
        from .native_software import accept_verification

        response = await self._native.configure_products(
            {
                "gateway": self._guest_gateway(),
                "domains": guest_product_domains(self),
                "hostname": LifeWorldCuaEnvironment._guest_hostname(self),
                "cli_apps": {app.app_id: app.domain for app in self._cli_apps},
                "clients": clients,
                "native_software": self._native_software,
                # Agent shell commands must stay in the work cgroup even when
                # the Task exposes legitimate product CLI interfaces. Trusted
                # controller probes opt into their own mode explicitly.
                "product_shell_access": False,
            }
        )
        accept_verification(self, self._native_software, response["native_software"])

    @property
    def _native_terminal(self):
        return self._native is not None and self._native.terminal

    def _guest_gateway(self) -> str:
        return (
            getattr(self._native_carrier, "gateway", None)
            or getattr(self._native, "gateway", None)
            or GUEST_GATEWAY
        )

    def guest_model_base_url(self, base_url: str) -> str:
        """Resolve the bound model service before writing any guest configuration.

        Only the dedicated model port crosses the guest network boundary. Native
        clients may store the endpoint in a file instead of an environment variable.
        """
        upstream = os.environ["LIFEWORLD_MODEL_BASE_URL"].rstrip("/")
        if base_url.rstrip("/") not in {upstream, upstream + "/v1"}:
            raise ValueError("model endpoint is not the bound native model service")
        # v3.6 F-11: an ordinary-looking API host name instead of a private
        # address; the guest's local resolver maps it to the same gateway.
        return f"http://{GUEST_MODEL_HOST}:8000" + base_url[len(upstream) :]

    def _native_environment(self, environment):
        result = dict(environment or {})
        upstream = os.environ["LIFEWORLD_MODEL_BASE_URL"].rstrip("/")
        for key, value in result.items():
            if key.endswith(("BASE_URL", "API_BASE")) and isinstance(value, str):
                if value.rstrip("/") in {upstream, upstream + "/v1"}:
                    result[key] = self.guest_model_base_url(value)
        return result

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
        if self._native is None:
            raise RuntimeError("native guest has not been attached")
        return await self._native.open_native_process(
            argv,
            self._native_environment(env),
            cwd,
            process_user=process_user,
            log_dir=log_dir,
            episode_primary=episode_primary,
            unrestricted_work=unrestricted_work,
        )

    async def complete_native_bootstrap(self, process, receipt):
        if self._native is None:
            raise RuntimeError("native guest has not been attached")
        await self._native.complete_bootstrap(process, receipt)
        status = await self._native.status(fresh=True)
        handoff = status.get("handoff")
        if (
            not isinstance(handoff, dict)
            or handoff.get("world_initial_input_ns") != receipt.world_time_ns
            or handoff.get("initial_input_receipt") != receipt.receipt
        ):
            # Infrastructure evidence, not an Agent outcome (R134 raised a bare
            # KeyError here and was scored as a non-retryable Agent failure).
            raise WorldEngineFaultError(
                "native bootstrap evidence differs from the input receipt",
                code="native_bootstrap_evidence_invalid",
                phase="agent_setup",
            )
        _atomic_write_json(
            self.trial_paths.trial_dir / "native-bootstrap.json",
            {
                "schema_id": "lifeworld.native-bootstrap",
                "run_id": status["run_id"],
                "handoff": handoff,
            },
        )
        await self._capture_native_clock(status)

    async def _capture_native_clock(self, status):
        """Publish an existing read-only health observation, without a new RPC."""
        handoff = status.get("handoff") or {}
        if not isinstance(handoff, dict):
            return
        epoch, relative = status.get("epoch_ns"), status.get("now_ns")
        initial, receipt = (
            handoff.get("world_initial_input_ns"),
            handoff.get("initial_input_receipt"),
        )
        if (
            not isinstance(status.get("run_id"), str)
            or not status["run_id"]
            or any(
                type(value) is not int or value < 0
                for value in (epoch, relative, initial, receipt)
            )
            or not epoch <= initial <= epoch + relative < 2**63
        ):
            return
        value = {
            "schema_id": "lifeworld.world-clock-observation",
            "trial": self.session_id,
            "run_id": status["run_id"],
            "epoch_ns": epoch,
            "relative_ns": relative,
            "world_time_ns": epoch + relative,
            "world_initial_input_ns": initial,
            "initial_input_receipt": receipt,
            "observed_at": datetime.now(UTC).isoformat(),
        }
        try:
            from harbor.utils.evidence_executor import clock_io

            await clock_io(
                _atomic_write_clock_observation,
                self.trial_paths.trial_dir / "world-clock.json",
                value,
            )
        except OSError as error:
            self.logger.warning(
                "World clock observation could not be published: %s",
                type(error).__name__,
            )

    async def exec(
        self,
        command,
        cwd=None,
        env=None,
        timeout_sec=None,
        user=None,
        suppress_stdout=None,
        unrestricted_work=False,
        on_started=None,
        on_finished=None,
    ):
        if self._native is None:
            raise RuntimeError("ordinary commands require the native guest")
        if user not in (None, "user", "1000", 1000):
            raise ValueError("native commands require the evaluated guest user")
        from .native_execution import execute

        return await execute(
            self._native,
            command,
            cwd=cwd or "/home/user",
            env=self._native_environment(env),
            timeout=timeout_sec or self._default_exec_timeout_sec,
            unrestricted_work=unrestricted_work,
            on_started=on_started,
            on_finished=on_finished,
        )

    async def _assert_detached_liveness(self) -> None:
        """Stop resident work when its exact Engine Pod disappears or is unknown."""
        if not getattr(self, "_engine_watch_active", False):
            return
        prior = getattr(self, "_engine_identity_failure", None)
        if prior is not None:
            raise prior
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                await asyncio.wait_for(
                    self._engine.assert_running_identity(timeout_sec=5), timeout=6
                )
                return
            except EnginePodIdentityLostError as error:
                self._engine_identity_failure = error
                raise
            except Exception as error:
                last_error = error
                if attempt < 2:
                    await asyncio.sleep(1)
        failure = WorldEngineFaultError(
            "Engine Pod identity could not be confirmed after three checks: "
            f"{type(last_error).__name__}: {last_error}",
            code="world_engine_identity_unconfirmed",
        )
        self._engine_identity_failure = failure
        raise failure from last_error

    async def resume_development_preview(self) -> dict[str, Any]:
        """Controller-only activation; the desktop never receives this route."""
        if self._engine.config.engine_env.get("LIFEWORLD_PREVIEW_PAUSED") != "1":
            raise RuntimeError("this environment is not a development preview")
        return await self._engine.request_privileged("POST", "/preview/resume", body={})

    async def development_package_records(
        self, query: dict[str, str]
    ) -> dict[str, Any]:
        if self._engine.config.engine_env.get("LIFEWORLD_PREVIEW_PAUSED") != "1":
            raise RuntimeError("this environment is not a development preview")
        suffix = "?" + urlencode(query) if query else ""
        return await self._engine.request_privileged(
            "GET", "/packages/records" + suffix
        )

    async def development_preview_logs(self) -> str:
        if self._engine.config.engine_env.get("LIFEWORLD_PREVIEW_PAUSED") != "1":
            raise RuntimeError("this environment is not a development preview")
        return await self._engine.read_logs()

    def bind_participant_budget(self, *, phase: str, timeout_sec: float | None) -> None:
        from lifeworld.model_service.participant_budget import publish_budget

        root = os.environ.get("LIFEWORLD_MODEL_GATEWAY_STATE")
        if root:
            publish_budget(root, self.session_id, phase=phase, timeout_sec=timeout_sec)

    async def before_agent_execution(self) -> None:
        await super().before_agent_execution()
        if not self._desktop_recording_config.enabled:
            return
        self._desktop_recorder = DesktopRecordingController(
            cua=self.cua,
            output_dir=self.trial_paths.media_dir / "desktop",
            session_id=self.session_id,
            config=self._desktop_recording_config,
            logger=self.logger,
        )
        try:
            await self._desktop_recorder.start()
        except Exception:
            self.logger.warning(
                "Optional desktop recording failed to start", exc_info=True
            )

    async def after_agent_execution(self) -> None:
        from .model_gateway import close_participant_services

        try:
            await close_participant_services(self._participant_services)
        finally:
            terminal_status = None
            try:
                from .setup_diagnostics import capture_runtime_terminal

                try:
                    terminal_status = await capture_runtime_terminal(self)
                except Exception:
                    self.logger.exception("Could not save native terminal diagnostics")
                finally:
                    try:
                        terminal_time = None
                        if isinstance(terminal_status, dict):
                            epoch, current = (
                                terminal_status.get("epoch_ns"),
                                terminal_status.get("now_ns"),
                            )
                            if type(epoch) is int and type(current) is int:
                                terminal_time = epoch + current
                        await self._audit_native_schedule_time(
                            terminal_time, final=True
                        )
                    finally:
                        await self._stop_desktop_recording()
            finally:
                await super().after_agent_execution()

    async def _stop_desktop_recording(self) -> None:
        recorder, self._desktop_recorder = self._desktop_recorder, None
        if recorder is not None:
            try:
                await recorder.stop()
            except Exception:
                self.logger.warning(
                    "Optional desktop recording failed to finalize", exc_info=True
                )

    async def after_agent_artifacts(self) -> None:
        try:
            config = self._desktop_recording_config
            if config.enabled and config.terminal_panel:
                composer = TerminalRecordingComposer(
                    output_dir=self.trial_paths.media_dir / "desktop",
                    agent_dir=self.trial_paths.agent_dir,
                    terminal_width=config.terminal_width,
                    columns=config.terminal_columns,
                    rows=config.terminal_rows,
                    crf=config.crf,
                    timeout_sec=config.composition_timeout_sec,
                    logger=self.logger,
                )
                try:
                    await composer.compose_async()
                except Exception:
                    self.logger.warning(
                        "Optional terminal video composition failed", exc_info=True
                    )
        finally:
            await super().after_agent_artifacts()

    def _validate_cua_mcp_config(self) -> None:
        """Require exactly the servers this trial's product surface calls for.

        The check is about what the agent must *not* have as much as what it
        must. A desktop trial with an extra MCP server would have a structured
        shortcut past the GUI it is meant to operate by sight; a terminal trial
        with the desktop bridge would have a desktop it is meant not to have.
        """
        servers = self.task_env_config.mcp_servers
        expected = {
            app.domain: (
                self._app_bridge_command,
                [app.app_id, "--host", app.domain],
            )
            for app in self._cli_apps
        }
        if "gui" in self._interfaces:
            expected["cua-desktop"] = (self._cua_bridge_command, [])
        if len(servers) != len(expected) or {server.name for server in servers} != set(
            expected
        ):
            raise ValueError(
                "LifeWorld MCP servers must exactly match Task app_interfaces"
            )
        for server in servers:
            command, args = expected[server.name]
            if (
                server.transport != "stdio"
                or server.command != command
                or list(server.args) != args
            ):
                raise ValueError(
                    f"LifeWorld invalid sealed product bridge: {server.name}"
                )

    async def _assert_cua_bridge(self) -> None:
        bridge = shlex.quote(self._cua_bridge_command)
        boundary = " && ".join(
            [
                f"test -f {bridge}",
                f"test -x {bridge}",
                f"test ! -w {bridge}",
                f'test "$(stat -c %u {bridge})" = 0',
                f'test "$(stat -c %a {bridge})" = 755',
            ]
        )
        result = await self.exec(
            boundary + " && " + shlex.join([self._cua_bridge_command, "--list-tools"]),
            timeout_sec=90,
            unrestricted_work=True,
        )
        if result.return_code != 0:
            raise RuntimeError(
                "LifeWorld desktop-control bridge is missing, writable, or cannot "
                "report its tools: "
                f"{(result.stderr or result.stdout or '')[-500:]}"
            )
        stdout = result.stdout or ""
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        try:
            tool_names = set(json.loads(lines[-1]))
        except (IndexError, TypeError, json.JSONDecodeError) as error:
            raise RuntimeError(
                "LifeWorld desktop-control bridge returned an invalid tool list"
            ) from error
        # The exact catalog, not a subset. A subset check would let a bridge
        # gain an action nobody reviewed -- and the one action that must never
        # exist is a wait: simulated time advances only through ordinary sleep, so
        # a bridge-level wait would be a hidden second clock.
        if tool_names != DESKTOP_ACTION_CATALOG:
            missing = sorted(DESKTOP_ACTION_CATALOG - tool_names)
            unexpected = sorted(tool_names - DESKTOP_ACTION_CATALOG)
            raise RuntimeError(
                "LifeWorld CUA bridge tool surface violates the current contract: "
                f"missing={missing} unexpected={unexpected}"
            )

    async def _install_app_product_bridge(self) -> None:
        bridge = shlex.quote(self._app_bridge_command)
        result = await self.exec(
            " && ".join(
                [
                    f"test -f {bridge}",
                    f"test -x {bridge}",
                    f"test ! -w {bridge}",
                    f'test "$(stat -c %u {bridge})" = 0',
                    f'test "$(stat -c %a {bridge})" = 4755',
                    "test -r /etc/app-connector/hosts",
                ]
            ),
            unrestricted_work=True,
        )
        if result.return_code:
            raise RuntimeError(
                "LifeWorld product bridge is missing, writable, or the native "
                "application catalogue is unavailable: "
                f"{(result.stderr or result.stdout or '')[-500:]}"
            )

    async def _assert_app_product_bridge(self) -> None:
        """Product liveness belongs to the first real Agent MCP call.

        The sealed launcher is verified once while preparing the product surface.
        Reopening it here would add another host operation before the Agent exists
        and can deadlock native bootstrap.
        """

    async def _materialize_agent_filesystem(self) -> None:
        controller_path = (
            Path(self.environment_dir).parent / _CONTROLLER_RUNTIME_FILENAME
        )
        bundle_root = Path(self.environment_dir) / "lifeworld-agent-files"
        if not controller_path.is_file() and not bundle_root.exists():
            return
        if not controller_path.is_file() or not bundle_root.is_dir():
            raise RuntimeError("incomplete controller-side agent filesystem bundle")
        try:
            controller = json.loads(controller_path.read_text(encoding="utf-8"))
            manifest = controller.get("agent_filesystem")
            bundled = json.loads(
                (bundle_root / "manifest.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(
                "invalid controller-side agent filesystem bundle"
            ) from error
        if not isinstance(manifest, dict) or manifest != bundled:
            raise RuntimeError("agent filesystem manifest integrity mismatch")
        if self._persona_transfer is None:
            raise RuntimeError("persona file transport is unavailable")
        materializer = DesktopFilesystemMaterializer(
            bundle_root=bundle_root,
            manifest=manifest,
            persona_user=self._cua_user,
            transport=self._persona_transfer,
        )
        await materializer.materialize()
        self.logger.info(
            "materialized %d controller-authored desktop overlay entries",
            len(materializer.entries),
        )

    async def _prepare_file_artifacts(self) -> None:
        if self.persistent_workspace:
            return
        path = Path(self.environment_dir).parent / "verifier" / "task.json"
        if not path.is_file():
            return
        verifier = json.loads(path.read_text(encoding="utf-8"))
        if verifier["evaluation"] == {"mode": "none"}:
            return
        specs = validate_artifacts(
            verifier["evaluation"]["evaluation"].get("artifacts", [])
        )
        if not specs:
            return
        if self._persona_transfer is None:
            raise RuntimeError("file artifact capture requires persona file transport")
        self._file_artifacts = ArtifactSnapshots(
            specs=specs,
            directory=self.trial_paths.verifier_dir / "file-artifacts",
            persona_user=self._cua_user,
            capture=self._persona_transfer.snapshot_file,
            discover=(
                self._persona_transfer.discover_files
                if any("candidates" in spec for spec in specs)
                or implicit_document_policy(specs) is not None
                else None
            ),
        )
        await self._file_artifacts.collect("initial")

    async def _freeze_file_artifacts(self) -> None:
        if self._file_artifacts is not None:
            await self._file_artifacts.collect("final")
        if self._persona_transfer is not None and self._native_terminal:
            from harbor.environments.lifeworld.background_artifacts import (
                collect_background_artifacts,
            )

            await collect_background_artifacts(
                self.trial_paths.agent_dir, self._persona_transfer.snapshot_file
            )

    async def _assert_unprivileged_guest(self) -> None:
        result = await self.exec(
            'test "$(id -u)" = 1000 && test "$(id -g)" = 1000 && '
            "test ! -x /usr/bin/sudo && test ! -r /usr/local/lib/desktop-helpers/guest_process.py"
        )
        if result.return_code:
            raise RuntimeError("native guest account isolation failed")

    async def _assert_gateway_reachable(self) -> None:
        assert self._engine.public_base_url is not None
        gateway = self._guest_gateway()
        base_url = f"http://{gateway}"
        metadata_checks = [
            shlex.join(
                [
                    "python3",
                    "-c",
                    "import socket\n"
                    "probe=socket.socket()\n"
                    "probe.settimeout(2)\n"
                    "try:\n"
                    f" probe.connect(({gateway!r},80))\n"
                    " print('lifeworld-connect=ok')\n"
                    "except OSError as error:\n"
                    " print('lifeworld-connect-error=',error.errno,error)\n"
                    " raise\n"
                    "finally:\n"
                    " probe.close()\n",
                ]
            ),
            "printf 'lifeworld-cgroup='; cat /proc/self/cgroup; "
            "printf 'lifeworld-route='; ip -4 route show; "
            "printf 'lifeworld-address='; ip -4 address show dev eth0",
        ]
        negative_probes = []
        for path in (
            "session/bootstrap",
            "healthz",
            "health",
            "call",
            "notify",
            "ask_user",
            "app-help",
            "state",
            "advance",
            "worldtime",
            "calendar",
            "calllog",
            "tools",
        ):
            negative_probes.append(
                (
                    f"path:{path}",
                    shlex.join(
                        [
                            "curl",
                            "--silent",
                            "--fail",
                            "--max-time",
                            "5",
                            f"{base_url}/{path}",
                        ]
                    ),
                )
            )
        if self._engine.pod_ip:
            for port in (
                self._engine.config.public_port,
                self._engine.config.privileged_port,
            ):
                negative_probes.append(
                    (
                        f"pod-port:{port}",
                        shlex.join(
                            [
                                "curl",
                                "--silent",
                                "--fail",
                                "--connect-timeout",
                                "2",
                                "--max-time",
                                "3",
                                f"http://{self._engine.pod_ip}:{port}/health",
                            ]
                        ),
                    )
                )

        probe_commands = []
        for index, (_, command) in enumerate(negative_probes):
            probe_commands.append(f"{command} >/dev/null 2>&1 & p{index}=$!")
        for index, (label, _) in enumerate(negative_probes):
            probe_commands.append(
                f'wait "$p{index}" && {{ printf '
                f"{shlex.quote('lifeworld-unexpectedly-reachable=' + label + '\\n')} "
                ">&2; failed=1; } || true"
            )
        probes = "{ failed=0; " + "; ".join(probe_commands) + '; [ "$failed" -eq 0 ]; }'
        checks = [*metadata_checks, probes]
        # Never request an app page from the guest here. Its handler can wait on
        # the Engine while the Engine waits for this host command, freezing the
        # virtual clock before curl's deadline fires. This stage verifies network
        # reachability and route isolation; typed product checks verify apps.
        result = await self.exec(
            " && ".join(checks),
            timeout_sec=45,
            unrestricted_work=True,
        )
        if result.return_code != 0:
            details = "\n".join(
                value.strip()
                for value in (result.stdout, result.stderr)
                if value and value.strip()
            )
            host_gateway = ""
            try:
                if self._native_carrier is None:
                    raise RuntimeError("native carrier is not attached for diagnostics")
                diagnostic = self._native_carrier.command(
                    "printf 'lifeworld-listeners='; "
                    "ss -ltn 2>/dev/null | awk '$4 ~ /:80$|:443$|:8000$/ "
                    '{printf "%s,", $4}\' || true; '
                    "printf '\\nlifeworld-netns='; ip netns list 2>/dev/null; "
                    "for ns in $(ip netns list 2>/dev/null | awk '{print $1}'); do "
                    "printf '\\nlifeworld-nft-%s=' \"$ns\"; "
                    'ip netns exec "$ns" nft list ruleset 2>/dev/null '
                    "| tr '\\n' ' '; "
                    "printf '\\nlifeworld-address-%s=' \"$ns\"; "
                    'ip netns exec "$ns" ip -4 address show uplink 2>/dev/null '
                    "| tr '\\n' ' '; "
                    "printf '\\nlifeworld-route-%s=' \"$ns\"; "
                    'ip netns exec "$ns" ip -4 route show 2>/dev/null '
                    "| tr '\\n' ' '; done",
                    20,
                )
                while isawaitable(diagnostic):
                    diagnostic = await diagnostic
                host_gateway = str(diagnostic).strip()
            except Exception as diagnostic_error:
                host_gateway = f"host gateway diagnostic failed: {diagnostic_error}"
            if host_gateway:
                details += "\n" + host_gateway
            raise RuntimeError(
                "CUA VM cannot reach the isolated application gateway: "
                f"{details[-2000:]}"
            )

    async def _assert_gateway_with_retry(self) -> None:
        for attempt in range(2):
            try:
                await self._assert_gateway_reachable()
                return
            except TimeoutError:
                if attempt == 1:
                    raise
                delay = 2**attempt
                self.logger.warning(
                    "LifeWorld gateway probe timed out; retrying in %ss",
                    delay,
                )
                await asyncio.sleep(delay)

    async def _assert_desktop_clients_ready(self) -> None:
        """Probe installed products after their config and session exist.

        Gateway reachability precedes installation. Desktop launch checks require
        the sealed artifact and persona-owned session written by installation,
        and must run as the final unprivileged user before presenting the desktop.
        """
        from .client_delivery import launch_argv

        websites = [
            f"https://{app.domain}/"
            for app in self._gui_apps
            if app.gui_client.get("kind") == "website"
        ]
        if websites:
            source = Path(__file__).with_name("product_readiness.py").read_text()
            result = await self.exec(
                shlex.join(["python3", "-I", "-c", source, json.dumps(websites)]),
                timeout_sec=180,
                unrestricted_work=True,
            )
            if result.return_code != 0:
                raise RuntimeError(
                    "Product HTTPS readiness failed: " + (result.stderr or "")[-500:]
                )

        for app in self._gui_apps:
            if app.gui_client.get("kind") not in {"native", "web_desktop"}:
                continue
            result = await self.exec(
                shlex.join(launch_argv(self._cua_user, app.app_id, check=True))
                + " >/dev/null",
                timeout_sec=30,
                unrestricted_work=True,
            )
            if result.return_code != 0:
                raise RuntimeError(
                    f"Installed client {app.app_id} ({app.gui_client['adapter']}) "
                    "is unavailable: "
                    f"{(result.stderr or result.stdout or '')[-500:]}"
                )

    async def _install_app_launchers(self) -> None:
        if not self._engine.public_base_url:
            raise RuntimeError("application gateway URL is unavailable")
        gateway_base = f"http://{self._guest_gateway()}"
        entries: list[tuple[DesktopApp, str, str]] = []
        names = [public_launcher_name(app) for app in self._gui_apps]
        if len(set(names)) != len(names):
            raise ValueError("two desktop applications share a public launcher name")
        for app in self._gui_apps:
            url = f"https://{app.domain}/"
            if app.gui_client.get("kind") in {"native", "web_desktop"}:
                from .client_delivery import launch_argv

                command = launch_argv(self._cua_user, app.app_id)
                icon = (
                    "/opt/product-clients/"
                    + app.gui_client["artifact_digest"][7:]
                    + "/icon.svg"
                )
            else:
                icon = app.icon
                command = _browser_argv(self._browser_command, url=url)
                command = [url if arg.startswith("--app=") else arg for arg in command]
            desktop_entry = "\n".join(
                [
                    "[Desktop Entry]",
                    "Type=Application",
                    "Version=1.0",
                    f"Name={app.name}",
                    f"Comment=打开{app.name}",
                    f"Exec={shlex.join(command)}",
                    f"Icon={icon}",
                    "Terminal=false",
                    "Categories=Network;",
                    "StartupNotify=true",
                    # Websites open in Chrome (window class set by Chrome);
                    # installed native clients keep their package-id class.
                    "StartupWMClass="
                    + (
                        app.app_id
                        if app.gui_client.get("kind") in {"native", "web_desktop"}
                        else public_launcher_name(app)
                    ),
                    "",
                ]
            )
            filename = f"{public_launcher_name(app)}.desktop"
            payload = base64.b64encode(desktop_entry.encode()).decode()
            entries.append((app, filename, payload))

        stale_filenames = sorted(
            {domain.split(".", 1)[0] + ".desktop" for domain in _APP_DOMAINS.values()}
        )
        stale_launchers = " ".join(
            path
            for filename in stale_filenames
            for path in (
                f'"$home_dir/Desktop/{filename}"',
                f'"$home_dir/.local/share/applications/{filename}"',
            )
        )
        commands = [
            "set -eu;",
            'home_dir="$(getent passwd "$(id -un)" | cut -d: -f6)";',
            'test -n "$home_dir";',
            'mkdir -p "$home_dir/Desktop" "$home_dir/.local/share/applications"',
            '"$home_dir/.local/share/icons/hicolor/scalable/apps";',
            'rm -f "$home_dir/Desktop/lifeworld-"*.desktop;',
            'rm -f "$home_dir/.local/share/applications/lifeworld-"*.desktop;',
            'rm -f "$home_dir/.local/share/icons/hicolor/scalable/apps/lifeworld-"*.svg;',
            f"rm -f {stale_launchers};",
        ]
        for app, filename, payload in entries:
            if app.gui_client.get("kind") == "website":
                commands.extend(
                    [
                        "curl --silent --show-error --fail --max-time 15",
                        # This is an immutable GET. A brief shared gateway
                        # replacement must not discard the whole native PC.
                        "--retry 2 --retry-delay 1 --retry-max-time 30",
                        f"--header {shlex.quote(f'Host: {app.domain}')}",
                        f"{gateway_base}/gui/assets/icons/{app.app_id}.svg",
                        # curl owns the file so a retry can truncate it instead
                        # of concatenating response bodies through redirection.
                        f'--output "$home_dir/.local/share/icons/hicolor/scalable/apps/{app.icon}.svg";',
                    ]
                )
            commands.extend(
                [
                    f"printf %s {shlex.quote(payload)} | base64 -d >",
                    f'"$home_dir/.local/share/applications/{filename}";',
                    f'cp "$home_dir/.local/share/applications/{filename}"',
                    f'"$home_dir/Desktop/{filename}";',
                    f'chmod 0700 "$home_dir/.local/share/applications/{filename}"',
                    f'"$home_dir/Desktop/{filename}";',
                    "if command -v gio >/dev/null 2>&1; then",
                    'uid="$(id -u)";',
                    'env XDG_RUNTIME_DIR="/run/user/$uid"',
                    'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus"',
                    f'gio set "$home_dir/Desktop/{filename}"',
                    "metadata::trusted true >/dev/null 2>&1 || true;",
                    "fi;",
                ]
            )
        commands.extend(
            [
                "if command -v update-desktop-database >/dev/null 2>&1; then",
                'update-desktop-database "$home_dir/.local/share/applications"',
                ">/dev/null 2>&1 || true;",
                "fi;",
            ]
        )
        from . import desktop_catalog

        browser_name = Path(self._browser_command[0]).name
        if browser_name not in {
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        }:
            raise ValueError(
                "The desktop application catalogue requires Chrome or Chromium"
            )
        if any(
            value.startswith(("--user-data-dir", "--profile-directory"))
            for value in self._browser_command
        ):
            raise ValueError(
                "The desktop catalogue uses the persona's default browser profile"
            )
        public_apps = [
            {
                "name": app.name,
                "domain": app.domain,
                "url": f"https://{app.domain}/",
                "icon": app.icon,
                "launcher": filename,
            }
            for app, filename, _ in entries
            if app.gui_client.get("kind") == "website"
        ]
        source = Path(desktop_catalog.__file__).read_bytes()
        encoded_source = base64.b64encode(source).decode()
        encoded_input = base64.b64encode(
            json.dumps(
                {"apps": public_apps, "browser": browser_name}, ensure_ascii=False
            ).encode()
        ).decode()
        commands.append(
            "python3 -c "
            + shlex.quote(
                "import base64;exec(compile(base64.b64decode("
                + repr(encoded_source)
                + "), '<desktop-bookmarks>', 'exec'))"
            )
            + " "
            + shlex.quote(encoded_input)
            + ";"
        )
        script = " ".join(commands)
        owned = "bash -c " + shlex.quote(script)
        result = await self.cua.run_command(
            self.shell_dialect.wrap(owned), timeout_sec=90
        )
        if result.return_code != 0:
            raise RuntimeError(
                "failed to register LifeWorld desktop applications: "
                f"{(result.stderr or result.stdout or '')[-500:]}"
            )

    async def _assert_cua_display(self) -> None:
        budget = self._kwargs.get("desktop_ready_timeout_sec", 600)
        if type(budget) is not int or not 1 <= budget <= 1800:
            raise ValueError("desktop_ready_timeout_sec must be 1..1800")
        readiness = Path(__file__).with_name("browser_readiness.py").read_text()
        try:
            async with asyncio.timeout(budget):
                ready = await self.exec(
                    shlex.join(["python3", "-I", "-c", readiness, "--desktop-session"]),
                    timeout_sec=budget,
                )
                if ready.return_code:
                    raise RuntimeError(
                        "desktop session readiness failed: "
                        + (ready.stderr or "")[-500:]
                    )
                result = await self.cua.command(
                    "get_screen_size", {}, timeout_sec=budget, retry_transport=False
                )
        except (CuaTransportError, CuaCommandError) as error:
            raise RuntimeError("failed to query the LifeWorld CUA display") from error
        size = result.get("size") or {}
        width = size.get("width")
        height = size.get("height")
        if (
            result.get("success") is False
            or not isinstance(width, int)
            or isinstance(width, bool)
            or not isinstance(height, int)
            or isinstance(height, bool)
            or width <= 0
            or height <= 0
        ):
            raise RuntimeError(
                f"LifeWorld CUA display reported an invalid size: {size!r}"
            )

    async def _configure_desktop_appearance(self) -> None:
        """Apply clean compositor, panel, wallpaper, and desktop icon settings."""
        script = Path(__file__).with_name("desktop_appearance.py").read_text()
        result = await self.exec(
            shlex.join(["python3", "-I", "-c", script, "--apply"]),
            timeout_sec=60,
            unrestricted_work=True,
        )
        if result.return_code != 0:
            self.logger.warning(
                "Desktop appearance configuration returned %s: %s",
                result.return_code,
                (result.stderr or result.stdout or "")[-500:],
            )

    async def _prewarm_browser(self) -> None:
        """Verify a real rendered page, close the setup browser, hand off the desktop."""
        if not any(app.gui_client.get("kind") == "website" for app in self._gui_apps):
            return
        budget = self._kwargs.get("browser_ready_timeout_sec", 600)
        if type(budget) is not int or not 1 <= budget <= 1800:
            raise ValueError("browser_ready_timeout_sec must be 1..1800")
        command = [
            "{url}" if item.startswith("--app=") else item
            for item in self._browser_command
            if item not in {"--kiosk", "--start-fullscreen"}
        ]
        if "--new-window" not in command:
            command.insert(1, "--new-window")
        arguments = {
            "argv": _browser_argv(command, url="{url}"),
            "profile": BROWSER_PROFILE + "/Default",
            "log": f"/home/{self._cua_user}/.cache/browser-start.log",
        }
        script = Path(__file__).with_name("browser_prewarm.py").read_text()
        try:
            ready = await self.exec(
                shlex.join(["python3", "-I", "-c", script, json.dumps(arguments)]),
                timeout_sec=budget,
                unrestricted_work=True,
            )
        except ClassifiedTrialError:
            # Native transport and carrier faults keep their own classification.
            raise
        except TimeoutError as error:
            raise RuntimeError(
                "LifeWorld browser prewarm did not complete within its host budget"
            ) from error
        if ready.return_code != 0:
            raise RuntimeError(
                "LifeWorld browser prewarm failed: "
                + (ready.stderr or ready.stdout or "")[-1500:]
            )
        if '"stage": "desktop_handoff_ready"' not in (ready.stdout or ""):
            raise RuntimeError(
                "LifeWorld browser prewarm omitted its desktop handoff receipt"
            )
        await asyncio.to_thread(
            (self.trial_paths.trial_dir / "browser-prewarm.jsonl").write_text,
            ready.stdout,
        )
        # The prewarm created the profile's cookie store and closed the
        # browser: the Agent's first browser start is already signed in.
        await self._seed_browser_sessions()

    async def _seed_browser_sessions(self) -> None:
        """I-19: sign the persona's browser in to its protected websites.

        The Engine mints one device session per protected website (privileged
        ``POST /browser-sessions``); the cookies are written into the closed
        Chrome profile as trusted controller work over stdin, so they appear
        in no argv, log, receipt or trial artifact. The agent shell is denied
        the profile by the guest kernel. An Engine without this route keeps
        the previous behaviour (sites ask for a login).
        """
        try:
            seeded = await self._engine.request_privileged(
                "POST", "/browser-sessions", body={}
            )
        except EngineHttpError as error:
            if "unknown path: /browser-sessions" not in str(error):
                raise
            self.logger.warning(
                "World Engine predates browser sign-in seeding; "
                "protected websites will ask for a login"
            )
            return
        rows = seeded.get("sessions") if isinstance(seeded, dict) else None
        if not isinstance(rows, list) or not all(
            isinstance(row, dict)
            and {"app_id", "host", "name", "value", "signed_in"} <= set(row)
            for row in rows
        ):
            raise WorldEngineFaultError(
                "World Engine returned invalid browser sessions",
                code="browser_sessions_invalid",
                phase="environment_setup",
            )
        summary = [
            {"app_id": row["app_id"], "host": row["host"], "signed_in": row["signed_in"]}
            for row in rows
        ]
        if rows:
            from .native_execution import execute

            script = Path(__file__).with_name("browser_sessions.py").read_text()
            payload = json.dumps(
                [
                    {key: row[key] for key in ("host", "name", "value")}
                    for row in rows
                ],
                separators=(",", ":"),
            ).encode()
            result = await execute(
                self._native,
                shlex.join(
                    [
                        "python3",
                        "-I",
                        "-c",
                        script,
                        json.dumps({"profile_root": BROWSER_PROFILE}),
                    ]
                ),
                cwd="/home/user",
                env=self._native_environment(None),
                timeout=120,
                unrestricted_work=True,
                stdin=payload,
            )
            if (
                result.return_code != 0
                or '"stage": "browser_sessions_written"' not in (result.stdout or "")
            ):
                # Degrade, never fail setup: the sites then ask for a login,
                # as before I-19, and the user can still sign in on the
                # Agent's behalf (I-18). Engine device sessions stay unused.
                reason = (result.stderr or result.stdout or "")[-1500:]
                # No browser holds these device sessions: withdraw them so a
                # delegated sign-in reports browser_not_provisioned honestly.
                try:
                    await self._engine.request_privileged(
                        "POST", "/browser-sessions/withdraw", body={}
                    )
                except EngineHttpError as error:
                    if "unknown path: /browser-sessions/withdraw" not in str(error):
                        raise
                self.logger.warning(
                    "LifeWorld browser sign-in seeding failed; protected "
                    "websites will ask for a login: %s",
                    reason,
                )
                await asyncio.to_thread(
                    (self.trial_paths.trial_dir / "browser-sessions.json").write_text,
                    json.dumps(
                        {
                            "degraded": True,
                            "reason": reason,
                            "sessions": [
                                {**row, "signed_in": False} for row in summary
                            ],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                )
                return
        # Public receipt: which sites start signed in, never a cookie value.
        await asyncio.to_thread(
            (self.trial_paths.trial_dir / "browser-sessions.json").write_text,
            json.dumps({"sessions": summary}, ensure_ascii=False, indent=2) + "\n",
        )

    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        if self._persona_transfer is None:
            raise RuntimeError("native persona transport is not ready")
        await self._persona_transfer.upload_file(source_path, target_path)

    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        if self._persona_transfer is None:
            raise RuntimeError("native persona transport is not ready")
        await self._persona_transfer.upload_dir(source_dir, target_dir)

    async def is_dir(self, path: str, user: str | int | None = None) -> bool:
        if self._native_terminal:
            assert self._native is not None
            result = await self._native.snapshot_stat(path)
            return result["entry"]["kind"] == "directory"
        # Once the guest is sealed, file transfers run as the persona. Probe
        # with that same identity: the control service cannot sudo to root.
        if self._persona_transfer is not None:
            user = self._cua_user
        return await super().is_dir(path, user=user)

    async def is_file(self, path: str, user: str | int | None = None) -> bool:
        if self._native_terminal:
            assert self._native is not None
            result = await self._native.snapshot_stat(path)
            return result["entry"]["kind"] == "file"
        if self._persona_transfer is not None:
            user = self._cua_user
        return await super().is_file(path, user=user)

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as output:
            offset = 0
            while True:
                data = await self.read_file_range(
                    source_path, offset=offset, length=4 * 1024 * 1024
                )
                output.write(data)
                offset += len(data)
                if len(data) < 4 * 1024 * 1024:
                    break

    async def read_file_range(
        self, source_path: str, *, offset: int, length: int
    ) -> bytes:
        trusted = re.fullmatch(
            re.escape(SESSIONS_ROOT)
            + r"/([a-f0-9]{32})/(stdout(?:\.timing)?\.jsonl|stderr\.txt)",
            source_path,
        )
        if trusted:
            if self._native is None:
                raise RuntimeError("native evidence transport is unavailable")
            return await self._native.read_evidence(
                trusted[1], trusted[2], offset=offset, length=length
            )
        if self._persona_transfer is None:
            raise RuntimeError("native persona transport is not ready")
        return await self._persona_transfer.read_file_range(
            source_path, offset=offset, length=length
        )

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        if source_dir == "/logs/agent":
            source_dir = self._guest_agent_log_dir
        if self._persona_transfer is None:
            raise RuntimeError("native persona transport is not ready")
        await self._persona_transfer.download_dir(source_dir, target_dir)

    async def start_manual_execution(self):
        process = await self.open_native_process(
            ["/bin/cat"], {}, "/home/user", episode_primary=True
        )
        receipt = await process.send(b"manual-session\n")
        await self.complete_native_bootstrap(process, receipt)
        output = await process.receive()
        await process.acknowledge(output.receipt)
        self._manual_primary = process

    async def finish_manual_execution(self):
        process = getattr(self, "_manual_primary", None)
        if process is not None:
            await process.close(force=True)
            await self.freeze_evidence_high_water()

    async def begin_human_inspection(self):
        if self._native is None:
            raise RuntimeError("native guest is unavailable")
        return await self._native._request("/inspection/start", {})

    async def human_participant_rpc(self, method, body=None):
        import httpx

        if self._kwargs.get("user_mode") != "human":
            raise ValueError("本次运行未选择人工用户")
        result = []
        async with httpx.AsyncClient(timeout=35) as client:
            for service in self._participant_services:
                response = await client.request(
                    method,
                    service["base_url"].rstrip("/").removesuffix("/v1")
                    + "/participants/human",
                    headers={"Authorization": "Bearer " + service["auth_token"]},
                    json=body,
                )
                if method == "POST" and response.status_code == 409:
                    continue
                response.raise_for_status()
                if method == "POST":
                    return response.json()
                result.extend(response.json()["turns"])
        if method == "POST":
            raise ValueError("人工用户会话尚未就绪")
        return {"turns": result}

    async def open_human_turn(self, request_id):
        if self._kwargs.get("user_mode") != "human":
            raise ValueError("本次运行未选择人工用户")
        return await self._engine.request_privileged(
            "POST",
            "/human-turn",
            body={"message": "human-intervention", "request_id": request_id},
            timeout_sec=self._kwargs.get("human_wait_timeout_sec", 3600),
        )

    async def verify(
        self,
        *,
        task: Task,
        trial_paths: TrialPaths,
        override_env: dict[str, str] | None = None,
    ) -> VerifierResult:
        await self._freeze_file_artifacts()
        # I-11: the cut frozen at the agent's native terminal is authoritative;
        # without one (no terminal signal) the cut is taken now and labelled.
        frozen_at_agent_end = self._evidence_high_water is not None
        snapshots = (
            dict(self._evidence_high_water)
            if frozen_at_agent_end
            else await self._collect_engine_artifacts(strict=True)
        )
        rewards, score_breakdown = await self._score(
            task=task,
            trial_paths=trial_paths,
            snapshots=snapshots,
            override_env=override_env,
        )
        if isinstance(score_breakdown, dict):
            score_breakdown = {
                **score_breakdown,
                "evidence_frozen_at_agent_end": frozen_at_agent_end,
            }
        _atomic_write_json(trial_paths.reward_json_path, rewards)
        if score_breakdown is not None:
            _atomic_write_json(trial_paths.score_breakdown_path, score_breakdown)
        return VerifierResult(
            rewards=rewards,
            score_breakdown=score_breakdown,
            status=(score_breakdown or {}).get("status"),
            failures=(score_breakdown or {}).get("failures") or [],
        )

    async def _score(
        self,
        *,
        task: Task,
        trial_paths: TrialPaths,
        snapshots: dict[str, Path],
        override_env: dict[str, str] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        from functools import partial

        from harbor.utils.evidence_executor import verifier_io
        from .judge_transport import OwnedJudgeTransport

        # Evidence parsing stays off the loop. Model sockets belong to this
        # scope: stop them before joining the scorer, including retries.
        async with OwnedJudgeTransport(
            **(
                {
                    "termination_path": trial_paths.trial_dir
                    / "judge-terminations.json",
                    "trial": self.session_id,
                    "model": self._judge_model_service["model"],
                }
                if self._judge_model_service is not None
                else {}
            ),
        ) as transport:
            return await verifier_io(
                partial(
                    self._score_sync,
                    task=task,
                    trial_paths=trial_paths,
                    snapshots=snapshots,
                    override_env=override_env,
                    read_response=transport.read_response,
                ),
                on_cancel=transport.cancel,
            )

    def _score_sync(
        self,
        *,
        task: Task,
        trial_paths: TrialPaths,
        snapshots: dict[str, Path],
        override_env: dict[str, str] | None,
        read_response,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        from harbor.utils.verification import judge_deadline

        verifier_task_path = task.paths.task_dir / "verifier" / "task.json"
        if not verifier_task_path.is_file():
            raise ValueError("LifeWorld task is missing verifier/task.json")
        if "evidence" not in snapshots:
            raise ValueError("LifeWorld verification requires an evidence snapshot")
        verifier_task = json.loads(verifier_task_path.read_text(encoding="utf-8"))
        if not isinstance(verifier_task, dict):
            raise ValueError("LifeWorld verifier/task.json must contain an object")
        if "task_id" not in verifier_task:
            raise ValueError("LifeWorld verifier/task.json is missing task_id")
        verifier_task_id = verifier_task["task_id"]
        if not isinstance(verifier_task_id, str) or not verifier_task_id.strip():
            raise ValueError(
                "LifeWorld verifier/task.json task_id must be a non-empty string"
            )
        if "evaluation" not in verifier_task:
            raise ValueError("LifeWorld verifier/task.json is missing evaluation")
        declaration = verifier_task["evaluation"]
        if not isinstance(declaration, dict):
            raise ValueError(
                "LifeWorld verifier/task.json evaluation declaration must be an object"
            )
        if declaration == {"mode": "none"}:
            return None, {
                "schema_id": "lifeworld.scorecard",
                "task_id": verifier_task_id,
                "evaluation_mode": "none",
                "status": "UNSCORED",
                "valid": False,
                "task_success": None,
                "failures": [],
            }
        if "mode" in declaration:
            raise ValueError("Invalid explicit evaluation mode")
        if "evaluation" not in declaration:
            raise ValueError(
                "LifeWorld verifier/task.json evaluation declaration is missing evaluation"
            )
        evaluation = declaration["evaluation"]
        evidence = json.loads(snapshots["evidence"].read_text(encoding="utf-8"))
        from .judge_recovery import (
            CheckpointedJudge,
            prepare_scoring,
            finish_scoring,
            _digest,
        )

        client = None
        if self._judge_model_service is not None:
            inputs = prepare_scoring(
                source=trial_paths.trial_dir,
                trial=self.session_id,
                task=verifier_task,
                evidence_path=snapshots["evidence"],
                instruction=getattr(task, "instruction", ""),
                service=self._judge_model_service,
            )
            client = CheckpointedJudge(
                RuntimeJudgeClient(
                    self._judge_model_service,
                    read_response=read_response,
                    deadline=judge_deadline(1200),
                ),
                trial_paths.trial_dir,
                _digest(inputs),
            )
        rewards, scorecard = LifeWorldTaskVerifier(
            task_id=verifier_task_id,
            evaluation=evaluation,
            evidence=evidence,
            agent_dir=trial_paths.agent_dir,
            native_input_path=trial_paths.agent_dir / "native-user-delivery.jsonl",
            artifact_dir=trial_paths.verifier_dir / "file-artifacts",
            task_instruction=getattr(task, "instruction", ""),
            judge_concurrency=4,
            judge=client,
        ).evaluate()
        if client is not None:
            finish_scoring(trial_paths.trial_dir, scorecard)
        return rewards, scorecard

    async def _collect_engine_artifacts(self, *, strict: bool) -> dict[str, Path]:
        """Capture once at terminal/verification, never during live log refresh."""
        cached = getattr(self, "_collected_engine_artifacts", None)
        if cached is not None:
            return dict(cached)
        output_dir = self.trial_paths.verifier_dir
        output_dir.mkdir(parents=True, exist_ok=True)
        capture_path = output_dir / "world_snapshot_capture.json"
        if not self._engine.started:
            _atomic_write_json(
                capture_path,
                {
                    "schema_id": "harbor.lifeworld-owner-snapshot-capture",
                    "status": "unavailable",
                    "controller_only": True,
                    "reason": "World Engine is not running during artifact collection",
                },
            )
            if strict:
                raise WorldEngineFaultError(
                    "LifeWorld Engine is not running during artifact collection",
                    code="world_engine_unavailable_for_verification",
                    phase="evidence_collection",
                )
            self._artifacts_collected = True
            return {"world_snapshot_capture": capture_path}

        snapshots: dict[str, Path] = {}
        endpoints = {
            "world_state": "/state",
            "engine_calls": "/calllog",
            "worldtime": "/worldtime",
            "evidence": "/evidence",
        }
        minimum_world_sec = None
        for name, endpoint in endpoints.items():
            path = output_dir / f"{name}.json"
            try:
                payload = await self._engine.request_privileged("GET", endpoint)
            except Exception as error:
                if strict:
                    _atomic_write_json(
                        capture_path,
                        {
                            "schema_id": "harbor.lifeworld-owner-snapshot-capture",
                            "status": "unavailable",
                            "controller_only": True,
                            "minimum_world_sec": minimum_world_sec,
                            "reason": f"Cannot collect {endpoint}: {error}",
                        },
                    )
                    raise
                self.logger.warning(
                    "could not collect LifeWorld privileged artifact %s", endpoint
                )
                continue
            _atomic_write_json(path, payload)
            snapshots[name] = path
            if name == "evidence":
                minimum_world_sec = payload.get("world_sec")

        try:
            if type(minimum_world_sec) is not int or minimum_world_sec < 0:
                raise WorldEngineFaultError(
                    "LifeWorld evidence does not identify its world_sec cut",
                    code="world_snapshot_capture_failed",
                    phase="evidence_collection",
                )
            raw, capture = await self._engine.capture_world_snapshot(
                minimum_world_sec=minimum_world_sec
            )
            snapshot_path = output_dir / "world_snapshot.json"
            _atomic_write_bytes(snapshot_path, raw)
            _atomic_write_json(capture_path, capture)
            snapshots["world_snapshot"] = snapshot_path
            snapshots["world_snapshot_capture"] = capture_path
        except Exception as error:
            _atomic_write_json(
                capture_path,
                {
                    "schema_id": "harbor.lifeworld-owner-snapshot-capture",
                    "status": "unavailable",
                    "controller_only": True,
                    "minimum_world_sec": minimum_world_sec,
                    "reason": str(error),
                },
            )
            snapshots["world_snapshot_capture"] = capture_path
            if strict:
                raise
            self.logger.warning(
                "could not collect complete LifeWorld owner snapshot: %s", error
            )
        trial_dir = getattr(self.trial_paths, "trial_dir", None)
        if "world_snapshot" in snapshots and trial_dir is not None:
            # Simulated world money is best effort and never blocks evidence.
            from harbor.environments.lifeworld.world_money import export_world_money

            await asyncio.to_thread(
                export_world_money,
                snapshots["world_snapshot"],
                trial_dir,
                self.environment_dir,
                self.session_id,
                self.logger,
            )

        logs = await self._engine.read_logs()
        if logs:
            _atomic_write_bytes(output_dir / "engine.log", logs.encode("utf-8"))
        self._artifacts_collected = True
        if "world_snapshot" in snapshots and all(
            name in snapshots for name in endpoints
        ):
            self._collected_engine_artifacts = dict(snapshots)
        return snapshots

    async def _pre_stop_hook(self) -> None:
        await self._stop_desktop_recording()
        if not self._artifacts_collected:
            await self._collect_engine_artifacts(strict=False)

    async def stop(self, delete: bool) -> None:
        from .model_gateway import close_participant_services

        try:
            try:
                # An unfinished native cut can hold the World lifecycle gate
                # while waiting for an Actor. Retire that inference owner
                # before collecting snapshots through the same gate. The
                # verifier's terminal evidence cut is already frozen.
                await close_participant_services(self._participant_services)
            finally:
                await self._pre_stop_hook()
        finally:
            try:
                if self._native_carrier is not None:
                    await self._native_carrier.close()
            finally:
                await self._stop_carrier_and_engine(delete)

    async def _stop_carrier_and_engine(self, delete):
        try:
            await self._host_carrier.stop(delete)
        finally:
            await self._engine.stop(delete=delete)

    async def freeze_evidence_high_water(self) -> dict[str, Path]:
        """Capture the verifier input cut at the observed agent terminal.

        Cleanup, recording, and controller latency may continue afterwards, but
        verification must never replace this cut with later World state.
        """
        await self._freeze_file_artifacts()
        if self._evidence_high_water is None:
            self._evidence_high_water = await self._collect_engine_artifacts(
                strict=True
            )
        return dict(self._evidence_high_water)


class LifeWorldLocalEnvironment(LifeWorldCuaEnvironment):
    """The same native runtime and verifier with the guest on this machine.

    v3.7 local backend: no leased VM. The machine needs root (or passwordless
    sudo), nftables and CAP_NET_ADMIN/CAP_SYS_ADMIN; the runtime bundle may be
    a local ``file://`` archive.
    """

    carrier_kind = "local"

    @staticmethod
    def type() -> EnvironmentType:
        return EnvironmentType.LIFEWORLD_LOCAL
