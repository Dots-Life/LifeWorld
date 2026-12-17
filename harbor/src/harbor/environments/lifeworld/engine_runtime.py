from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import hashlib
import json
from datetime import UTC, datetime
import logging
import math
import os
import re
import secrets
import shlex
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


from harbor.environments.lifeworld.dataset_mount import (
    DATASET_VERIFY_INIT,
    DatasetMountConfig,
    prepare_dataset_mount,
)
from harbor.environments.lifeworld.engine_artifact_store import (
    EngineArtifactStore,
    artifact_root,
)
from harbor.environments.lifeworld.product_assets import (
    declared_website_paths,
    nginx_path,
)
from harbor.environments.lifeworld.engine_task_artifact import (
    TaskArtifact,
    prepare_task_artifact,
)
from harbor.models.trial.outcome import (
    ClassifiedTrialError,
    CleanupPendingError,
    ModelServiceFaultError,
    WorldEngineFaultError,
)
from harbor.utils.cleanup import cleanup_deadline


# Exact site-protection routes served by the Engine for website clients.
PASSPORT_PATHS = (
    "sdk.js",
    "captcha",
    "login",
    "token",
    "verify",
    "sms/send",
    "sms/notice",
    "sms/verify",
)

_DNS_LABEL_RE = re.compile(r"[^a-z0-9-]+")
_GUI_APP_RE = re.compile(r"[a-z][a-z0-9_-]*")
_GUI_HOST_RE = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}"
)
_RESERVED_GUI_HOST_SUFFIXES = (".localhost", ".local", ".test", ".invalid", ".example")


def validate_application_hosts(hosts):
    """Use the same public application host policy before and during launch."""
    normalized = []
    for host in hosts:
        if not isinstance(host, str):
            raise ValueError("engine_gui_hosts contains an invalid application host")
        host = host.strip().lower()
        if not _GUI_HOST_RE.fullmatch(host) or host.endswith(
            _RESERVED_GUI_HOST_SUFFIXES
        ):
            raise ValueError(
                "engine_gui_hosts contains an invalid application host: " + host
            )
        normalized.append(host)
    if len(set(normalized)) != len(normalized):
        raise ValueError("engine_gui_hosts must contain unique hosts")


# The product surfaces a gateway can publish. Mirrors the World-owned interface
# names; a gateway cannot invent a third, because nothing downstream serves it.
_GATEWAY_INTERFACES = ("gui", "cli")
_PRIVILEGED_EXEC_RC_MARKER = "__LIFEWORLD_PRIVILEGED_EXEC_RC="
# Printed on stderr by the Engine-side shell before it reads its stdin gate.
# The controller releases the request ("GO" + body) only after observing it,
# so an exec that never visibly starts can never have delivered its request.
_PRIVILEGED_EXEC_STARTED = "__LIFEWORLD_PRIVILEGED_EXEC_STARTED"
_PRIVILEGED_EXEC_GATE = b"GO\n"
# Budget for the Kubernetes exec to spawn and report the start sentinel. It is
# separate from, and does not consume, the request's own timeout.
_PRIVILEGED_EXEC_START_SEC = 10.0
_EXEC_CALLER_GRACE_SEC = 15
_PRIVILEGED_GET_ATTEMPTS = 4
_PRIVILEGED_GET_RETRY_BASE_SEC = 0.5
# POSTs whose Engine handler is idempotent for an identical body, so a lost
# response (transport timeout) may be re-sent like a GET (v3.6 I-9). The
# trajectory ledger dedupes by external_event_id and rejects a conflicting
# fingerprint (lifeworld/actors/trajectory.py ActorTrajectory.append).
_IDEMPOTENT_PRIVILEGED_POSTS = frozenset({"/agent-trajectory", "/questions/status"})
# These operations emit JSON whitespace heartbeats while they own or wait for
# the World gate. Their total budget belongs to the enclosing Trial phase.
_STREAMED_PRIVILEGED_OPERATIONS = frozenset(
    [
        ("POST", path)
        for path in (
            "/ask_user",
            "/ask_user_async",
            "/user_messages/accept",
            "/phase_delivery",
            "/settle-current",
            "/human-turn",
        )
    ]
    + [
        ("GET", path)
        for path in (
            "/state",
            "/calllog",
            "/worldtime",
            "/evidence",
            "/persisted-state",
        )
    ]
)
# Export the last durable lifecycle cut after current-time settlement.
# Neither this command nor its result is exposed through the persona gateway.
_OWNER_SNAPSHOT_EXPORT = r"""
import base64, gzip, hashlib, json, os, urllib.request
port = int(os.environ.get("ENGINE_PRIVILEGED_PORT", "8079"))
url = f"http://127.0.0.1:{port}/persisted-state"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(url, timeout=180) as response:
    chunks = []
    while chunk := response.read1(65536):
        chunks.append(chunk)
        print(" ", end="", flush=True)
    data = b"".join(chunks)
print(json.dumps({"path": "/persisted-state", "sha256": hashlib.sha256(data).hexdigest(),
                  "size_bytes": len(data), "data": base64.b64encode(gzip.compress(data)).decode()}))
"""


def _validate_owner_snapshot(
    snapshot: Any, *, minimum_world_sec: int
) -> dict[str, Any]:
    """Reject summaries, stale cuts, and incomplete embedded commit journals."""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be an object")
    for section in ("systems", "apps", "kernel", "rng", "event_bus"):
        if not isinstance(snapshot.get(section), dict):
            raise ValueError(f"snapshot missing full {section} section")
    if not isinstance(snapshot.get("async_queue"), list) or "actors" not in snapshot:
        raise ValueError("snapshot missing async queue or actor state")
    for field in ("world_sec", "settled_to"):
        if type(snapshot.get(field)) is not int or snapshot[field] < 0:
            raise ValueError(f"snapshot {field} must be a nonnegative integer")
    settled_to = snapshot["settled_to"]
    if not snapshot["world_sec"] >= settled_to >= minimum_world_sec:
        raise ValueError("snapshot settled_to is stale or exceeds its world clock")
    if not isinstance(snapshot.get("datetime"), str):
        raise ValueError("snapshot datetime is missing")
    kernel = snapshot["kernel"]
    journal = kernel.get("event_store")
    if kernel.get("schema_id") != "lifeworld.kernel-runtime" or not isinstance(
        journal, dict
    ):
        raise ValueError("snapshot kernel event store is missing")
    commits = journal.get("commits")
    if journal.get("schema_id") != "lifeworld.event-store" or not isinstance(
        commits, list
    ):
        raise ValueError("snapshot complete commit journal is missing")
    if (
        type(journal.get("next_commit_seq")) is not int
        or journal["next_commit_seq"] != len(commits)
        or type(kernel.get("event_offset")) is not int
        or kernel["event_offset"] != len(commits) - 1
    ):
        raise ValueError("snapshot commit journal tail is incomplete")
    for sequence, commit in enumerate(commits):
        if (
            not isinstance(commit, dict)
            or type(commit.get("commit_seq")) is not int
            or commit["commit_seq"] != sequence
            or type(commit.get("world_sec")) is not int
            or not 0 <= commit["world_sec"] <= settled_to
            or not isinstance(commit.get("events"), list)
        ):
            raise ValueError("snapshot commit journal is discontinuous or beyond cut")
        for event in commit["events"]:
            if (
                not isinstance(event, dict)
                or type(event.get("at_sec")) is not int
                or not 0 <= event["at_sec"] <= settled_to
                or event.get("commit_seq") != sequence
                or event.get("commit_id") != commit.get("commit_id")
            ):
                raise ValueError(
                    "snapshot event journal is inconsistent with commit cut"
                )
    return {
        "schema_id": "harbor.lifeworld-owner-snapshot-capture",
        "status": "complete",
        "minimum_world_sec": minimum_world_sec,
        "settled_to": settled_to,
        "world_sec": snapshot["world_sec"],
        "world_time": snapshot["datetime"],
        "commit_count": len(commits),
        "event_offset": kernel["event_offset"],
        "last_commit_id": commits[-1].get("commit_id") if commits else None,
    }


# Only this single immutable file is mounted into the trusted init container.
# Verify the file and every archive member before extracting any task content.
_TASK_ARTIFACT_INIT = r"""
import hashlib, os, stat, sys, tarfile
from pathlib import Path
source, target = map(Path, sys.argv[1:3])
expected_digest, compressed_bytes, uncompressed_bytes = sys.argv[3:6]
with source.open("rb") as payload:
    info = os.fstat(payload.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_size != int(compressed_bytes):
        raise RuntimeError("Engine task artifact size mismatch")
    if hashlib.file_digest(payload, "sha256").hexdigest() != expected_digest:
        raise RuntimeError("Engine task artifact digest mismatch")
    payload.seek(0)
    with tarfile.open(fileobj=payload, mode="r:gz") as archive:
        members = archive.getmembers()
        names = set()
        for member in members:
            path = Path(member.name)
            if (not member.isfile() or path.is_absolute() or ".." in path.parts
                    or path.as_posix() in names):
                raise RuntimeError("Engine task artifact contains a non-file or invalid path")
            names.add(path.as_posix())
        if sum(member.size for member in members) != int(uncompressed_bytes):
            raise RuntimeError("Engine task artifact size mismatch")
        archive.extractall(target, members=members, filter="data")
"""
# The private native clock listener is separate from all product routes.
_NATIVE_GATEWAY_PORT = 8083
_SERVICE_TYPES = {
    "clusterip": "ClusterIP",
    "nodeport": "NodePort",
    "loadbalancer": "LoadBalancer",
}


class EnginePodFailedError(WorldEngineFaultError):
    pass


class EngineExecTransportError(WorldEngineFaultError):
    """The Kubernetes exec upgrade failed, independently of Engine HTTP."""

    def __init__(self, detail: str, *, retryable: bool = True) -> None:
        super().__init__(
            detail,
            code="world_engine_control_transport_failed",
            phase="world_engine_control",
            retryable=retryable,
        )


class PrivilegedExecNotStartedError(TimeoutError):
    """The exec never reported its start sentinel; its request was not sent.

    The Engine-side command blocks on the stdin gate until the controller has
    seen the sentinel, so even a non-idempotent request is safe to resend.
    """


def _gated_engine_command(script: str) -> list[str]:
    """Wrap a shell script in the start sentinel, stdin gate and RC marker."""
    return [
        "/bin/sh",
        "-c",
        (
            f"printf '%s\\n' {_PRIVILEGED_EXEC_STARTED} >&2; "
            # dash/bash read a pipe one byte at a time, so the request body
            # that follows the gate line stays in stdin for the script.
            "IFS= read -r gate || exit 125; "
            f'[ "$gate" = {_PRIVILEGED_EXEC_GATE.decode().strip()} ] || exit 125; '
            f"{script}; rc=$?; printf '\\n"
            f'{_PRIVILEGED_EXEC_RC_MARKER}%s\\n\' "$rc"'
        ),
    ]


class EnginePodIdentityLostError(WorldEngineFaultError):
    """The exact Pod owned by this runtime is definitively no longer running."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail, code="world_engine_identity_lost", phase="world_engine_liveness"
        )


class EngineResourceOwnershipError(WorldEngineFaultError):
    """Cleanup cannot establish ownership of the current named resources."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            detail, code="world_engine_ownership_conflict", phase="world_engine_cleanup"
        )


class EngineHttpError(WorldEngineFaultError):
    """The Engine answered with an HTTP error, rather than being unreachable."""


def _resource_name(session_id: str) -> str:
    stem = _DNS_LABEL_RE.sub("-", session_id.lower()).strip("-") or "trial"
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:10]
    return f"lw-{stem[:43].rstrip('-')}-{digest}"


def _string_mapping(value: Any, *, name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, (str, int, float, bool))
        for key, item in value.items()
    ):
        raise TypeError(f"{name} must be a string-keyed scalar mapping")
    return {key: str(item) for key, item in value.items()}


def _string_list(value: Any, *, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise TypeError(f"{name} must be a list of strings")
    if not all(isinstance(item, str) and item.strip() for item in value):
        raise TypeError(f"{name} must contain non-empty strings")
    return tuple(item.strip() for item in value)


def _excluded_nodes(value: Any) -> tuple[str, ...]:
    if type(value) is not list or any(
        type(node) is not str
        or len(node) > 253
        or any(
            len(label) > 63
            or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) is None
            for label in node.split(".")
        )
        for node in value
    ):
        raise ValueError(
            "engine_excluded_nodes must be a list of exact Kubernetes node names"
        )
    if len(set(value)) != len(value):
        raise ValueError("engine_excluded_nodes contains duplicate node names")
    return tuple(value)


def _service_gateway(value: Any) -> str | None:
    """Exact http(s) origin of the in-cluster Engine Service gateway."""
    if value in (None, ""):
        return None
    if type(value) is not str or not value.isascii() or value != value.strip():
        raise ValueError("engine_service_gateway must be an explicit origin")
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.port is None
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "engine_service_gateway must be http(s)://host:port with no path or credentials"
        )
    return value.rstrip("/")


@dataclass(frozen=True)
class EngineRuntimeConfig:
    image: str
    namespace: str
    gateway_image: str
    service_type: str
    service_port: int
    gateway_port: int
    public_port: int
    privileged_port: int
    gateway_host: str | None
    gateway_scheme: str
    gateway_url_template: str | None
    native_gateway_url_template: str | None
    gateway_node_port: int | None
    gui_apps: tuple[str, ...]
    gui_hosts: tuple[tuple[str, str], ...]
    # Explicit per-product selection, copied from the compiled Task.
    app_interfaces: dict[str, tuple[str, ...]]
    ready_timeout_sec: int
    kubeconfig: str | None
    kube_context: str | None
    image_pull_policy: str
    image_pull_secrets: tuple[str, ...]
    excluded_nodes: tuple[str, ...]
    task_files: tuple[str, ...]
    task_artifact_root: Path
    task_total_max_bytes: int
    engine_env: dict[str, str]
    timezone: str
    service_annotations: dict[str, str]
    pod_annotations: dict[str, str]
    engine_requests: dict[str, str]
    engine_limits: dict[str, str]
    gateway_requests: dict[str, str]
    gateway_limits: dict[str, str]
    engine_run_as_user: int
    engine_run_as_group: int
    dataset_mount: DatasetMountConfig | None
    node_selector: dict[str, str] = dataclass_field(default_factory=dict)
    # In-cluster gateway origin for controller access to ClusterIP Services
    # (harbor/engine_gateway in world-engine). Replaces one NodePort per Trial.
    service_gateway: str | None = None
    locale: str = "zh_CN.UTF-8"

    @classmethod
    def from_kwargs(cls, kwargs: dict[str, Any]) -> EngineRuntimeConfig:
        if "engine_task_secret_max_bytes" in kwargs:
            raise ValueError(
                "engine_task_secret_max_bytes is unsupported; configure shared task artifacts"
            )
        image = str(kwargs.get("engine_image") or "").strip()
        if not image:
            raise ValueError("LifeWorld CUA requires environment.kwargs.engine_image")

        # The trusted host creates a jail before dropping each package worker
        # to uid/gid 65534. A non-root host cannot enforce that boundary.
        run_as_user = kwargs.get("engine_run_as_user", 0)
        if type(run_as_user) is not int or run_as_user != 0:
            raise ValueError(
                "engine_run_as_user must be 0 for isolated package workers"
            )
        run_as_group = kwargs.get("engine_run_as_group", 65532)
        if type(run_as_group) is not int or run_as_group < 0:
            raise ValueError("engine_run_as_group must be a nonnegative integer")

        raw_service_type = str(kwargs.get("engine_service_type") or "NodePort").strip()
        service_type = _SERVICE_TYPES.get(raw_service_type.lower())
        if service_type is None:
            raise ValueError(
                "engine_service_type must be ClusterIP, NodePort, or LoadBalancer"
            )
        service_gateway = _service_gateway(kwargs.get("engine_service_gateway"))
        if service_gateway is not None:
            if service_type != "ClusterIP":
                raise ValueError("engine_service_gateway requires a ClusterIP Service")
            if kwargs.get("engine_gateway_url_template") or kwargs.get(
                "engine_native_gateway_url_template"
            ):
                raise ValueError(
                    "engine_service_gateway and Engine URL templates are exclusive"
                )

        from .runtime_capabilities import _app_interfaces

        if "engine_interface" in kwargs:
            raise ValueError("engine_interface is obsolete; use Task apps[].interfaces")
        app_interfaces = _app_interfaces(kwargs.get("engine_app_interfaces"))

        gui_apps = _string_list(kwargs.get("engine_gui_apps"), name="engine_gui_apps")
        # Pure native-software tasks explicitly declare an empty product set.
        # Missing or inconsistent declarations still fail the checks below.
        if len(set(gui_apps)) != len(gui_apps):
            raise ValueError("engine_gui_apps must contain unique application IDs")
        if any(not _GUI_APP_RE.fullmatch(app_id) for app_id in gui_apps):
            raise ValueError("engine_gui_apps contains an invalid application ID")

        if set(gui_apps) != set(app_interfaces):
            raise ValueError("engine apps diverge from app_interfaces")
        gui_host_mapping = kwargs.get("engine_gui_hosts")
        if not isinstance(gui_host_mapping, dict) or not all(
            isinstance(app_id, str) and isinstance(host, str)
            for app_id, host in gui_host_mapping.items()
        ):
            raise TypeError("engine_gui_hosts must be an app-id-to-host mapping")
        if set(gui_host_mapping) != set(gui_apps):
            raise ValueError("engine_gui_hosts keys must exactly match engine_gui_apps")
        gui_hosts = tuple(
            (app_id, gui_host_mapping[app_id].strip().lower()) for app_id in gui_apps
        )
        host_values = [host for _app_id, host in gui_hosts]
        validate_application_hosts(host_values)

        gateway_scheme = str(kwargs.get("engine_gateway_scheme") or "http").strip()
        if gateway_scheme not in {"http", "https"}:
            raise ValueError("engine_gateway_scheme must be http or https")

        task_files = _string_list(
            kwargs.get("engine_task_files") or ["persona.json"],
            name="engine_task_files",
        )

        engine_env = _string_mapping(kwargs.get("engine_env"), name="engine_env")
        timezone = str(
            engine_env.get("LIFEWORLD_TIMEZONE")
            or kwargs.get("engine_timezone")
            or "Asia/Shanghai"
        ).strip()
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"invalid LifeWorld timezone: {timezone!r}") from error
        engine_env["LIFEWORLD_TIMEZONE"] = timezone
        raw_locale = str(
            engine_env.get("LIFEWORLD_LOCALE")
            or kwargs.get("engine_locale")
            or "zh_CN.UTF-8"
        ).strip()
        locale_aliases = {
            "zh_CN.UTF-8": "zh_CN.UTF-8",
            "zh_CN.utf8": "zh_CN.UTF-8",
            "zh-CN": "zh_CN.UTF-8",
            "en_US.UTF-8": "en_US.UTF-8",
            "en_US.utf8": "en_US.UTF-8",
            "en-US": "en_US.UTF-8",
        }
        if raw_locale not in locale_aliases:
            raise ValueError(f"unsupported LifeWorld desktop locale: {raw_locale!r}")
        locale = locale_aliases[raw_locale]
        engine_env["LIFEWORLD_LOCALE"] = locale
        return cls(
            image=image,
            namespace=str(kwargs.get("engine_namespace") or "default"),
            gateway_image=str(
                kwargs.get("engine_gateway_image") or "nginx:1.27-alpine"
            ),
            service_type=service_type,
            service_port=int(kwargs.get("engine_service_port") or 8080),
            gateway_port=int(kwargs.get("engine_gateway_port") or 8082),
            public_port=int(kwargs.get("engine_public_port") or 8080),
            privileged_port=int(kwargs.get("engine_privileged_port") or 8079),
            gateway_host=(
                str(kwargs["engine_gateway_host"]).strip()
                if kwargs.get("engine_gateway_host")
                else None
            ),
            gateway_scheme=gateway_scheme,
            gateway_url_template=(
                str(kwargs["engine_gateway_url_template"]).strip()
                if kwargs.get("engine_gateway_url_template")
                else None
            ),
            native_gateway_url_template=(
                str(kwargs["engine_native_gateway_url_template"]).strip()
                if kwargs.get("engine_native_gateway_url_template")
                else None
            ),
            gateway_node_port=(
                int(kwargs["engine_gateway_node_port"])
                if kwargs.get("engine_gateway_node_port")
                else None
            ),
            gui_apps=gui_apps,
            gui_hosts=gui_hosts,
            app_interfaces=app_interfaces,
            # Opening may use its full 900-second budget before HTTP can listen.
            ready_timeout_sec=int(kwargs.get("engine_ready_timeout_sec") or 1200),
            excluded_nodes=_excluded_nodes(kwargs.get("engine_excluded_nodes", [])),
            kubeconfig=(
                str(kwargs["engine_kubeconfig"])
                if kwargs.get("engine_kubeconfig")
                else None
            ),
            kube_context=(
                str(kwargs["engine_kube_context"])
                if kwargs.get("engine_kube_context")
                else None
            ),
            image_pull_policy=str(
                kwargs.get("engine_image_pull_policy") or "IfNotPresent"
            ),
            image_pull_secrets=_string_list(
                kwargs.get("engine_image_pull_secrets"),
                name="engine_image_pull_secrets",
            ),
            task_files=task_files,
            task_artifact_root=artifact_root(kwargs.get("engine_task_artifact_root")),
            task_total_max_bytes=int(
                kwargs.get("engine_task_total_max_bytes") or 2 * 1024 * 1024 * 1024
            ),
            engine_env=engine_env,
            timezone=timezone,
            locale=locale,
            service_annotations=_string_mapping(
                kwargs.get("engine_service_annotations"),
                name="engine_service_annotations",
            ),
            pod_annotations=_string_mapping(
                kwargs.get("engine_pod_annotations"),
                name="engine_pod_annotations",
            ),
            node_selector=_string_mapping(
                kwargs.get("engine_node_selector"), name="engine_node_selector"
            ),
            service_gateway=service_gateway,
            engine_requests=_string_mapping(
                kwargs.get("engine_resource_requests")
                or {"cpu": "500m", "memory": "512Mi"},
                name="engine_resource_requests",
            ),
            engine_limits=_string_mapping(
                kwargs.get("engine_resource_limits") or {"memory": "2Gi"},
                name="engine_resource_limits",
            ),
            gateway_requests=_string_mapping(
                kwargs.get("engine_gateway_resource_requests")
                or {"cpu": "50m", "memory": "32Mi"},
                name="engine_gateway_resource_requests",
            ),
            gateway_limits=_string_mapping(
                kwargs.get("engine_gateway_resource_limits") or {"memory": "128Mi"},
                name="engine_gateway_resource_limits",
            ),
            engine_run_as_user=run_as_user,
            engine_run_as_group=run_as_group,
            dataset_mount=DatasetMountConfig.from_kwargs(kwargs),
        )


class _EngineResources[ConfigT: EngineRuntimeConfig]:
    """Shared resource naming, labels, and artifact store handle for Engine runtimes."""

    def __init__(
        self,
        *,
        session_id: str,
        config: ConfigT,
        logger: logging.Logger,
    ) -> None:
        self.session_id = session_id
        self.config = config
        self._artifact_store = EngineArtifactStore(
            config.task_artifact_root, config.namespace, session_id
        )
        self.logger = logger.getChild("engine")
        self.name = _resource_name(session_id)
        self.gateway_secret_name = f"{self.name}-gateway"
        self.service_name = f"{self.name}-app"
        self._pod_uid: str | None = None

    @property
    def pod_uid(self) -> str | None:
        """Retain the created runtime instance identity for safe recovery."""
        return self._pod_uid

    @property
    def labels(self) -> dict[str, str]:
        return {
            "lifeworld.engine/name": "lifeworld-engine",
            "lifeworld.engine/instance": self.name,
            "harbor.sh/session": hashlib.sha256(self.session_id.encode()).hexdigest()[
                :16
            ],
        }

    async def cleanup_abandoned(self) -> None:
        raise NotImplementedError("Engine backend must implement cleanup_abandoned()")

    def _close_clients(self) -> None:
        pass

    @property
    def artifact_store(self) -> EngineArtifactStore:
        return self._artifact_store




class LifeWorldEngineRuntime(_EngineResources[EngineRuntimeConfig]):
    """Backend-agnostic base for one isolated World Engine and its gateway."""

    def __init__(
        self,
        *,
        session_id: str,
        environment_dir: Path,
        config: EngineRuntimeConfig,
        logger: logging.Logger,
        artifact_staging_dir: Path | None = None,
    ) -> None:
        if not isinstance(config, EngineRuntimeConfig):
            raise TypeError("World Engine runtime requires EngineRuntimeConfig")
        super().__init__(session_id=session_id, config=config, logger=logger)
        if _NATIVE_GATEWAY_PORT in {
            config.gateway_port,
            config.public_port,
            config.privileged_port,
        }:
            raise ValueError("native time port must be separate from application ports")
        self.environment_dir = environment_dir.resolve()
        self.artifact_staging_dir = (
            artifact_staging_dir
            if artifact_staging_dir is not None
            else Path(tempfile.gettempdir())
        )
        self.native_token = secrets.token_urlsafe(32)
        self.native_base_url: str | None = None

        self.public_base_url: str | None = None
        self.pod_ip: str | None = None
        self._created = False

    @property
    def started(self) -> bool:
        return self._created

    def native_time_connection(self) -> dict[str, Any]:
        if self.native_base_url is None:
            raise RuntimeError("World native time endpoint is not resolved")
        return {
            "url": self.native_base_url + "/native-time",
            "headers": {"Authorization": "Bearer " + self.native_token},
        }

    @contextmanager
    def task_artifact(self) -> Iterator[TaskArtifact]:
        store = self.artifact_store
        store.staging_directory(self.environment_dir)
        self.artifact_staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with prepare_task_artifact(
            self.environment_dir,
            self.config.task_files,
            maximum_bytes=self.config.task_total_max_bytes,
            staging_dir=self.artifact_staging_dir,
        ) as artifact:
            yield store.publish(artifact)

    def _render_app_server(
        self, *, app_id: str, host: str, gateway_port: int, public_port: int
    ) -> str:
        """Publish the selected interfaces of one application on its own hostname.

        The default ``location / { return 404; }`` is what makes this a product
        rather than a window onto the engine: only the paths named here exist.
        A graphical trial therefore has no tool route to call, and a terminal
        trial has no page to load -- neither can reach past its own surface.
        """
        proxy = (
            "            proxy_set_header Host $host;\n"
            "            proxy_hide_header Server;\n"
            f"            proxy_pass http://127.0.0.1:{public_port};"
        )
        paths = []
        if "gui" in self.config.app_interfaces[app_id]:
            paths.extend(
                "        location = " + nginx_path(path) + " {"
                for path in declared_website_paths(self.environment_dir, app_id)
            )
            paths.extend(
                (
                    "        location = /app-client/operations {",
                    "        location = /app-client/call {",
                    "        location = /app-client/file-upload {",
                    "        location = /app-client/file-read {",
                    # The product Host already identifies the App. Static
                    # website clients use these same-origin endpoint paths.
                    "        location = /app-api/call {",
                    "        location = /app-api/file-upload {",
                    "        location = /app-api/file-read {",
                    f"        location = /app-api/{app_id}/call {{",
                    f"        location = /app-api/{app_id}/file-upload {{",
                    f"        location = /app-api/{app_id}/file-read {{",
                    f"        location ^~ /gui/{app_id}/ {{",
                    f"        location = /gui/{app_id} {{",
                    f"        location ^~ /gui/assets/apps/{app_id}/ {{",
                    f"        location = /gui/assets/icons/{app_id}.svg {{",
                    # Site protection (world-engine lifeworld/gui/site_protection.py)
                    # serves its sign-in, verification and signing endpoints
                    # under /passport/ for protected websites. Exact paths only.
                    *(
                        f"        location = /passport/{name} {{"
                        for name in PASSPORT_PATHS
                    ),
                )
            )
        if "cli" in self.config.app_interfaces[app_id]:
            paths.extend(
                (
                    f"        location = /mcp/{app_id}/tools {{",
                    f"        location = /mcp/{app_id}/call {{",
                )
            )
        locations = "\n\n".join(f"{opener}\n{proxy}\n        }}" for opener in paths)
        if "gui" in self.config.app_interfaces[app_id]:
            # GUI invalidations are a silent, long-lived subscription. Preserve
            # each frame as it arrives; a short inactivity timeout would force
            # browser reconnects even while the world has no business changes.
            locations += f"""

        location = /app-api/{app_id}/changes {{
            if ($request_method != GET) {{ return 405; }}
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_buffering off;
            proxy_cache off;
            proxy_next_upstream off;
            proxy_read_timeout 7d;
            gzip off;
{proxy}
        }}"""
        return f"""    server {{
        listen {gateway_port};
        server_name {host};
        absolute_redirect off;
        client_max_body_size 16m;

        location = / {{
{proxy}
        }}

{locations}

        location / {{ return 404; }}
    }}"""

    def render_gateway_config(self) -> str:
        public_port = self.config.public_port
        privileged_port = self.config.privileged_port
        gateway_port = self.config.gateway_port
        app_servers = "\n\n".join(
            self._render_app_server(
                app_id=app_id,
                host=host,
                gateway_port=gateway_port,
                public_port=public_port,
            )
            for app_id, host in self.config.gui_hosts
        )

        return f"""worker_processes 1;
error_log /dev/stderr warn;
pid /var/run/nginx.pid;

events {{ worker_connections 256; }}

http {{
    access_log off;
    server_tokens off;
    client_max_body_size 4m;

    server {{
        listen {gateway_port} default_server;
        server_name _;
        absolute_redirect off;

        location = /healthz {{
            allow 127.0.0.1;
            allow ::1;
            deny all;
            proxy_pass http://127.0.0.1:{public_port}/health;
        }}

        location = /session/bootstrap {{ return 404; }}

        location / {{ return 404; }}
    }}

    server {{
        listen {_NATIVE_GATEWAY_PORT};
        server_name _;
        location ~ ^/native-time/(bind|state|settle)$ {{
            if ($http_authorization != "Bearer {self.native_token}") {{ return 404; }}
            proxy_buffering off;
            proxy_next_upstream off;
            proxy_read_timeout 300s;
            proxy_send_timeout 300s;
            proxy_pass http://127.0.0.1:{privileged_port};
        }}
        location / {{ return 404; }}
    }}

{app_servers}
}}
"""


    def engine_environment(self):
        """The Engine container env and its validated dataset mount plan.

        Shared by the Kubernetes Pod and the single-machine Docker backend.
        """
        config = self.config
        sources = {
            name
            for name in ("LIFEWORLD_TASK_PACKAGE", "LIFEWORLD_WORKSPACE_SPEC")
            if config.engine_env.get(name)
        }
        if len(sources) != 1 or "LIFEWORLD_PERSONA" in config.engine_env:
            raise ValueError(
                "Engine requires exactly one current environment projection"
            )
        dataset_mount = prepare_dataset_mount(
            self.environment_dir,
            config.engine_env.get(
                "LIFEWORLD_WORKSPACE_SPEC"
                if "LIFEWORLD_WORKSPACE_SPEC" in config.engine_env
                else "LIFEWORLD_TASK_PACKAGE"
            ),
            config.dataset_mount,
            manifest_filename="workspace.json"
            if "LIFEWORLD_WORKSPACE_SPEC" in config.engine_env
            else "task.json",
        )
        engine_env = {
            **config.engine_env,
            "ENGINE_PORT": str(config.public_port),
            "ENGINE_PRIVILEGED_PORT": str(config.privileged_port),
            "LIFEWORLD_STATE": "/engine-state/world-state",
            "LIFEWORLD_NOTIF_DIR": "/engine-notifications",
        }
        # Dataset paths are generated only from the validated mount plan.
        # Never propagate controller paths or unselected ad-hoc env bindings.
        engine_env.pop("LIFEWORLD_DATASET_ROOT", None)
        engine_env.pop("LIFEWORLD_DATASET_BINDINGS", None)
        if dataset_mount is not None:
            engine_env.update(dataset_mount.environment)
        return engine_env, dataset_mount




    async def start(self) -> None:
        raise NotImplementedError('Engine backend must implement start()')


    def assert_running_identity(self) -> None:
        raise NotImplementedError('Engine backend must implement assert_running_identity()')





    async def request_privileged(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout_sec: float | None = 30,
    ) -> dict[str, Any]:
        if not path.startswith("/") or any(char.isspace() for char in path):
            raise ValueError(f"invalid privileged API path: {path!r}")
        method = method.upper()
        if method not in {"GET", "POST"}:
            raise ValueError(f"unsupported privileged API method: {method}")
        streaming = (method, path) in _STREAMED_PRIVILEGED_OPERATIONS

        url = f"http://127.0.0.1:{self.config.privileged_port}{path}"
        connect_timeout = "30" if timeout_sec is None else str(timeout_sec)
        curl = [
            "curl",
            "--silent",
            "--show-error",
            # --fail-with-body, not --fail: still a nonzero exit on an HTTP
            # error, but the body survives. The engine puts its traceback in
            # that body, and discarding it turned a 500 into "returned error:
            # 500" with no way to tell what actually broke -- the pod is gone by
            # the time anyone reads the log.
            "--fail-with-body",
            "--max-time",
            "0" if streaming or timeout_sec is None else str(timeout_sec),
            "--connect-timeout",
            connect_timeout,
            "--no-buffer",
            "--request",
            method,
            url,
        ]
        body_bytes = None
        if body is not None:
            body_bytes = json.dumps(body, separators=(",", ":")).encode()
            curl.extend(
                [
                    "--header",
                    "Content-Type: application/json",
                    "--data-binary",
                    "@-",
                ]
            )

        request_command = shlex.join(curl)
        if body_bytes is not None:
            request_command = f"head -c {len(body_bytes)} | {request_command}"
        command = _gated_engine_command(request_command)

        retryable_request = method == "GET" or (
            method == "POST" and path in _IDEMPOTENT_PRIVILEGED_POSTS
        )
        attempts = _PRIVILEGED_GET_ATTEMPTS
        for attempt in range(attempts):
            try:
                output, stderr, return_code = await self._dispatch_privileged_http(
                    method=method,
                    path=path,
                    command=command,
                    body_bytes=body_bytes,
                    timeout_sec=timeout_sec,
                    streaming=streaming,
                )
                break
            except Exception as error:
                handshake_status = (
                    getattr(error, "status_code", None)
                    if type(error).__name__ == "WebSocketBadStatusException"
                    else None
                )
                if handshake_status in {401, 403}:
                    raise EngineExecTransportError(
                        f"Kubernetes exec authorization rejected for Pod {self.name}: HTTP {handshake_status}",
                        retryable=False,
                    ) from error
                # An exec that never started never released its request, so
                # even a mutation may be resent; otherwise only pure reads.
                undelivered = isinstance(error, PrivilegedExecNotStartedError)
                if attempt + 1 < attempts and (retryable_request or undelivered):
                    delay = _PRIVILEGED_GET_RETRY_BASE_SEC * (2**attempt)
                    self.logger.warning(
                        "World Engine privileged %s transport failed (%d/%d), "
                        "retrying in %.1fs: %s: %s",
                        method,
                        attempt + 1,
                        attempts,
                        delay,
                        type(error).__name__,
                        error,
                    )
                    await asyncio.sleep(delay)
                    continue
                if handshake_status == 404:
                    raise EngineExecTransportError(
                        f"Kubernetes exec upgrade returned HTTP 404 for Pod {self.name}; "
                        "the private Engine request was not delivered"
                    ) from error
                raise WorldEngineFaultError(
                    f"World Engine privileged transport {method} {path} failed: "
                    f"{type(error).__name__}: {error}"
                ) from error
        if return_code == 22 or (streaming and return_code == 0):
            try:
                error_payload = json.loads(output)
            except (TypeError, json.JSONDecodeError):
                error_payload = None
            failure = (
                error_payload.get("failure")
                if isinstance(error_payload, dict)
                else None
            )
            if (
                isinstance(failure, dict)
                and set(failure) == {"status", "code", "owner", "phase", "message"}
                and failure["status"] == "MODEL_SERVICE_FAULTED"
                and failure["owner"] == "model_service"
                and failure["phase"] == "actor_inference"
                and failure["code"]
                in {"actor_model_http_error", "actor_model_transport_error"}
                and isinstance(failure["message"], str)
            ):
                raise ModelServiceFaultError(failure["message"], code=failure["code"])
            if (
                streaming
                and return_code == 0
                and isinstance(error_payload, dict)
                and "error" in error_payload
            ):
                raise EngineHttpError(
                    f"World Engine operation {method} {path} failed: "
                    f"{json.dumps(error_payload, ensure_ascii=False)[-4000:]}"
                )
        if return_code != 0:
            # The body first: on an HTTP error it carries the engine's own error
            # and traceback, which is the only account of what went wrong.
            detail = (output or stderr).strip() or "no response body"
            # curl --fail-with-body uses 22 for an actual HTTP error. A
            # connection failure during startup can still be transient.
            error_type = EngineHttpError if return_code == 22 else WorldEngineFaultError
            raise error_type(
                f"World Engine privileged request {method} {path} failed: "
                f"{detail[-4000:]}"
            )
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError as error:
            raise WorldEngineFaultError(
                f"World Engine privileged request returned invalid JSON: {path}"
            ) from error
        if not isinstance(parsed, dict):
            raise WorldEngineFaultError(
                f"World Engine privileged request returned non-object JSON: {path}"
            )
        return parsed

    async def _dispatch_privileged_http(
        self,
        *,
        method: str,
        path: str,
        command: list[str],
        body_bytes: bytes | None,
        timeout_sec: float | None,
        streaming: bool,
    ) -> tuple[str, str, int]:
        """Default transport: one-shot gated privileged exec command."""
        del method, path
        return await self._exec_engine_command(
            command,
            body_bytes=body_bytes,
            timeout_sec=timeout_sec,
            streaming=streaming,
        )

    async def _exec_engine_command(
        self,
        command: list[str],
        *,
        body_bytes: bytes,
        timeout_sec: float | None,
        streaming: bool,
    ) -> tuple[str, str, int]:
        raise NotImplementedError('Engine backend must implement _exec_engine_command()')

    async def capture_world_snapshot(
        self, *, minimum_world_sec: int, timeout_sec: int = 60
    ) -> tuple[bytes, dict[str, Any]]:
        """Flush and read a complete owner-state cut for controller verification.

        This uses the existing privileged zero-second advance, which settles the
        running clock and persists atomically. A paused or faulted Engine rejects
        it; capture must never resume the world merely to obtain evidence.
        """
        try:
            if type(minimum_world_sec) is not int or minimum_world_sec < 0:
                raise ValueError("evidence world_sec must be a nonnegative integer")
            flush = await self.request_privileged(
                "POST", "/settle-current", {}, timeout_sec=timeout_sec
            )
            if not isinstance(flush.get("world_time"), str):
                raise ValueError("snapshot flush did not acknowledge world_time")
            read_command = shlex.join(["python3", "-c", _OWNER_SNAPSHOT_EXPORT])
            command = _gated_engine_command(read_command)
            output, stderr, return_code = await self._exec_engine_command(
                command, timeout_sec=timeout_sec, streaming=True
            )
            if return_code:
                raise ValueError(
                    f"snapshot export failed: {(output or stderr)[-4000:]}"
                )
            envelope = json.loads(output)
            raw = gzip.decompress(base64.b64decode(envelope["data"], validate=True))
            digest = hashlib.sha256(raw).hexdigest()
            if digest != envelope["sha256"] or len(raw) != envelope["size_bytes"]:
                raise ValueError("snapshot export digest or byte count mismatch")
            snapshot = json.loads(raw)
            capture = _validate_owner_snapshot(
                snapshot, minimum_world_sec=minimum_world_sec
            )
            capture.update(
                {
                    "source": "engine-container-persisted-state",
                    "source_path": envelope["path"],
                    "controller_only": True,
                    "sha256": digest,
                    "size_bytes": len(raw),
                    "flush_world_time": flush["world_time"],
                    "captured_at": datetime.now(UTC).isoformat(),
                }
            )
            return raw, capture
        except Exception as error:
            raise WorldEngineFaultError(
                f"LifeWorld complete owner snapshot unavailable: {error}",
                code="world_snapshot_capture_failed",
                phase="evidence_collection",
            ) from error

    def read_logs(self, *, container: str = 'engine', tail_lines: int = 200) -> str:
        raise NotImplementedError('Engine backend must implement read_logs()')

    async def stop(self, *, delete: bool) -> None:
        raise NotImplementedError('Engine backend must implement stop()')
