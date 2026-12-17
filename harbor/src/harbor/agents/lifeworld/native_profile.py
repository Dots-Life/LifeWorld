"""World model and evidence bindings around benchmark-neutral native CUA sessions."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harbor_cua.codex_profile import CodexHarnessProfile
from harbor_cua.model_budget import PROVIDER_ID
from harbor_cua.guest_paths import agent_path
from harbor_cua.native_conversation import NativeTurnResult
from harbor_cua.stdio_transport import RemoteStdioTransport

from harbor.agents.base import LiveArtifact
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.environments.lifeworld.runtime_capabilities import (
    APP_GUI,
    APP_MCP,
    COMPUTER_CUA,
    COMPUTER_SHELL,
    EXPLICIT_FINAL_MESSAGE,
    NATIVE_USER_INPUT,
    ORDINARY_SLEEP,
    SHARED_MODEL_SERVICE,
    SYNC_ASK_USER,
    TRAJECTORY_SYNC,
)
from harbor.trial.agent_final_message import (
    AGENT_FINAL_MESSAGE_FILENAME,
    deliver_agent_final_message,
    load_agent_final_message,
)

from .codecs import NativeObservationReader
from .configuration import PROTOCOLS, VERSIONS, validate_token_limits
from .source_time import time_error, world_iso
from .terminal_evidence import TerminalEvidenceMixin
from .trajectory import write_trajectory
from .turn_protocol import PROTOCOL, profile_revision

CODEX_PROFILE = CodexHarnessProfile(
    profile_id="ordinary-desktop-codex",
    cli_version=VERSIONS["codex"],
    revision_factory=lambda: profile_revision(__file__),
    provider_name=PROVIDER_ID,
    provider_env_key="DESKTOP_MODEL_API_KEY",
    default_base_url="http://127.0.0.1:19968/v1",
    # The pinned guest Python runtime already includes the WebSocket client;
    # this transport does not start or depend on an OpenHands conversation.
    transport_python="/opt/openhands-sdk-venv/bin/python",
    require_preinstalled=True,
    provider_defaults={
        "wire_api": "responses",
        "stream_idle_timeout_ms": 600000,
        "stream_max_retries": 5,
        "request_max_retries": 5,
    },
    feature_defaults={"default_mode_request_user_input": True},
    manifest_metadata={"native_interface": "app-server"},
)


class NativeWorldProfile(TerminalEvidenceMixin, BaseInstalledAgent):
    REQUIRES_PREINSTALLED = True
    SETUP_TIMEOUT_IS_INFRASTRUCTURE = True
    HARNESS: str
    native_transport_root: str
    _native_result: NativeTurnResult
    _native_transport: RemoteStdioTransport | None
    _episode_completion: dict[str, Any] | None
    NATIVE_QUESTION = True
    SUPPORTS_ATIF = True
    CONTROLLER_OWNED_LOGS = True
    NATIVE_TURN_PROTOCOL = PROTOCOL

    def __init__(self, logs_dir: Path, *, version=None, **kwargs):
        expected = VERSIONS[self.HARNESS]
        if version is not None and version != expected:
            raise ValueError(f"{self.HARNESS} requires pinned version {expected}")
        super().__init__(logs_dir=logs_dir, version=expected, **kwargs)
        self._reader = NativeObservationReader(self.logs_dir, self.HARNESS)
        self._trajectory_signature = None
        self._episode_completion = None
        self._model_token_limits = {}
        service = self.model_service_config()
        if service is not None:
            self.bind_model_service(service)

    def model_service_config(self):
        base, key = (
            self._get_env("DESKTOP_MODEL_BASE_URL"),
            self._get_env("DESKTOP_MODEL_API_KEY"),
        )
        if not base or not key or not self.model_name:
            return None
        return {
            "protocol": PROTOCOLS[self.HARNESS],
            "base_url": base,
            "model": self.model_name,
            "api_key": key,
        }

    def _client_model(self) -> str:
        """Model name written into native client configuration (v3.6 F-3).

        The upstream name when the gateway bound one, else the platform alias
        (non-gateway callers). Evidence and accounting keep ``model_name``.
        """
        return getattr(self, "_visible_model", None) or self.model_name

    def bind_model_service(self, service):
        if service["protocol"] != PROTOCOLS[self.HARNESS]:
            raise ValueError("native model protocol does not match the profile")
        self._extra_env.update(
            DESKTOP_MODEL_BASE_URL=service["base_url"],
            DESKTOP_MODEL_API_KEY=service["api_key"],
        )
        # v3.6 F-3: native configs name the upstream model, not the alias.
        self._visible_model = service.get("visible_model") or None
        if self.HARNESS == "codex":
            self._base_url = service["base_url"].rstrip("/").removesuffix("/v1") + "/v1"
        if (
            self.HARNESS in {"opencode", "openhands-sdk", "openclaw", "dsh"}
            and "model_capabilities" in service
        ):
            self._model_capabilities = json.loads(service["model_capabilities"])
        if "model_token_limits" in service:
            self._model_token_limits = validate_token_limits(
                json.loads(service["model_token_limits"])
            )

    def native_token_limits(self):
        return validate_token_limits(self._model_token_limits)

    def supported_interfaces(self):
        return frozenset({"gui", "cli"})

    async def setup(self, environment):
        if self.HARNESS == "openhands-sdk" and not self._model_capabilities:
            raise ValueError(
                "OpenHands requires explicit model serialization capabilities"
            )
        user = str(environment.default_user)
        # The controller is outside the guest OS. Its preparation commands use
        # the same unprivileged guest account as the evaluated harness.
        if user not in {"user", "1000"}:
            raise ValueError("native World profiles require the evaluated guest user")
        if any(
            not callable(getattr(environment, name, None))
            for name in (
                "open_native_process",
                "complete_native_bootstrap",
                "guest_model_base_url",
            )
        ):
            raise time_error(
                "LifeWorld requires native process/time and model endpoint providers before agent setup"
            )
        service = self.model_service_config()
        if service is not None:
            self.bind_model_service(
                {
                    **service,
                    "base_url": environment.guest_model_base_url(service["base_url"]),
                }
            )
        await super().setup(environment)

    def get_version_command(self):
        if self.HARNESS == "dsh":
            return (
                "/usr/local/bin/node -p \"require('"
                + agent_path(
                    "dsh",
                    "node_modules/@deepseek-ai/dsh-sdk-jsonrpc-server/package.json",
                )
                + "').version\""
            )
        if self.HARNESS == "openhands-sdk":
            return "/opt/openhands-sdk-venv/bin/python -c \"import importlib.metadata; print(importlib.metadata.version('openhands-sdk'))\""
        return "/usr/local/bin/" + self.HARNESS + " --version"

    def parse_version(self, stdout):
        return (
            stdout.strip().removeprefix("codex-cli ").removeprefix("Version:").strip()
        )

    async def install(self, environment):
        # The native bundle pins the rootfs, client versions and adapter sources
        # by digest. Reopening a guest process during agent setup deadlocks
        # native bootstrap before the primary session can establish it.
        return None

    def runtime_capabilities(self):
        capabilities = {
            COMPUTER_SHELL,
            ORDINARY_SLEEP,
            TRAJECTORY_SYNC,
            EXPLICIT_FINAL_MESSAGE,
            NATIVE_USER_INPUT,
        }
        if self.NATIVE_QUESTION:
            capabilities.add(SYNC_ASK_USER)
        names = {server.name for server in self.mcp_servers}
        if "cua-desktop" in names:
            capabilities.update({COMPUTER_CUA, APP_GUI})
        if names - {"cua-desktop"}:
            capabilities.add(APP_MCP)
        if self.model_service_config():
            capabilities.add(SHARED_MODEL_SERVICE)
        return frozenset(capabilities)

    def live_artifacts(self):
        return (
            LiveArtifact(
                remote_path=self.native_transport_root + "/stdout.jsonl",
                local_name="native-events.jsonl",
                jsonl=True,
            ),
            LiveArtifact(
                remote_path=self.native_transport_root + "/stdout.timing.jsonl",
                local_name="native-events.timing.jsonl",
                jsonl=True,
            ),
            LiveArtifact(
                remote_path=self.native_transport_root + "/stderr.txt",
                local_name="native.stderr",
                jsonl=False,
            ),
        )

    def sync_observations(self):
        with self._reader.lock:
            self._reader.sync()
            source = self._reader.writer.path
            if source.exists():
                stat = source.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
                if signature != self._trajectory_signature:
                    if not self.model_name or not self._version:
                        raise ValueError(
                            "native evidence requires a model and pinned version"
                        )
                    write_trajectory(
                        self.logs_dir,
                        harness=self.HARNESS,
                        version=self._version,
                        model=self.model_name,
                    )
                    self._trajectory_signature = signature

    async def run(self, instruction, environment, context):
        self._episode_completion = None
        await super().run(instruction, environment, context)
        result = self._native_result
        receipt = (
            self._native_transport.exit_receipt
            if self._native_transport is not None
            else None
        )
        if receipt is None:
            raise time_error("native episode closed without a World-timed exit receipt")
        completed_at = receipt.world_time_ns
        termination_probe = getattr(environment, "execution_termination", None)
        termination = (
            await termination_probe(fresh=True) if callable(termination_probe) else None
        )
        if termination is not None:
            deadline = termination.get("world_time_ns")
            if (
                termination.get("reason") != "world_deadline"
                or type(deadline) is not int
            ):
                raise time_error(
                    "native completion has an invalid terminal World receipt"
                )
            if completed_at > deadline:
                # Process retirement can happen after the calendar is fenced.
                # Its raw receipt remains evidence, but this episode-completion
                # observation belongs to the actual committed terminal time.
                (self.logs_dir / "native-completion-time.json").write_text(
                    json.dumps(
                        {
                            "session_id": result.session_id,
                            "native_exit_world_time_ns": completed_at,
                            "observed_world_time_ns": deadline,
                            "termination": termination,
                        }
                    )
                )
                completed_at = deadline
        self._episode_completion = {
            "event_id": "cua:episode-complete:" + result.session_id,
            "kind": "run_complete",
            "data": {"message": result.message},
            "observed_at": world_iso(completed_at),
            "host_observed_at": datetime.now(UTC).isoformat(),
        }
        final_path = self.logs_dir / AGENT_FINAL_MESSAGE_FILENAME
        if final_path.exists():
            # LifeWorld environments publish this immutable delivery together
            # with the native terminal receipt.  The profile still supports
            # non-LifeWorld callers, so retain the fallback writer here while
            # rejecting any conflicting duplicate.
            delivered, _ = load_agent_final_message(final_path)
            if delivered != result.message:
                raise ValueError("native terminal delivery changed after commit")
        else:
            deliver_agent_final_message(final_path, result.message)
        # I-11: the terminal result is committed; freeze verifier evidence now.
        await self.signal_native_terminal()

    def finalize_observations(self):
        self.sync_observations()
        self._reader.sync(final=True)
        if self._episode_completion is not None:
            self._reader.writer.append(**self._episode_completion)
            self.sync_observations()

    def populate_context_post_run(self, context):
        self.sync_observations()
