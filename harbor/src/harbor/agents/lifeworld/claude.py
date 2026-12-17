"""World model/evidence binding around the shared CUA Claude execution layer."""

import json
import shlex
from datetime import UTC, datetime
from importlib.resources import files

from harbor_cua.claude_sdk import CuaClaudeSDK

from harbor.agents.base import LiveArtifact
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

from .events import ClaudeObservationReader
from .source_time import time_error, world_iso
from .terminal_evidence import TerminalEvidenceMixin
from .trajectory import TrajectoryState, write_trajectory
from .turn_protocol import PROTOCOL


class LifeWorldClaude(TerminalEvidenceMixin, CuaClaudeSDK):
    REQUIRES_PREINSTALLED = True
    SETUP_TIMEOUT_IS_INFRASTRUCTURE = True
    CONTROLLER_OWNED_LOGS = True
    DEFAULT_HARNESS_PROFILE_IMPORT_PATH = "harbor.agents.lifeworld.cua_profile:PROFILE"
    NATIVE_TURN_PROTOCOL = PROTOCOL

    def __init__(self, *args, extra_disallowed_tools=(), **kwargs):
        if isinstance(extra_disallowed_tools, str):
            extra_disallowed_tools = (extra_disallowed_tools,)
        # LifeWorld's network policy also applies when a caller supplies a
        # native tool-policy override. Keep benchmark-neutral CUA unchanged.
        super().__init__(
            *args,
            extra_disallowed_tools=(*extra_disallowed_tools, "WebSearch", "WebFetch"),
            **kwargs,
        )

    async def setup(self, environment):
        if any(
            not callable(getattr(environment, name, None))
            for name in ("open_native_process", "complete_native_bootstrap")
        ):
            raise time_error(
                "LifeWorld requires the native process/time provider before agent setup"
            )
        await super().setup(environment)

    @staticmethod
    def _claude_path_shell_prefix():
        return 'export PATH="/usr/local/bin:/usr/bin:/bin"; '

    async def install(self, environment):
        # The native bundle pins the rootfs and harness versions by digest. Do
        # not open another guest process before the primary Agent session.
        return None

    def model_service_config(self):
        base = (self._get_env("ANTHROPIC_BASE_URL") or "").strip()
        key = (self._get_env("ANTHROPIC_API_KEY") or "").strip()
        token = (self._get_env("ANTHROPIC_AUTH_TOKEN") or "").strip()
        model = (self.model_name or self._get_env("ANTHROPIC_MODEL") or "").strip()
        if not base or not model or not (key or token):
            return None
        return {
            "protocol": "anthropic",
            "base_url": base,
            "model": model,
            "api_key": key,
            "auth_token": token,
        }

    def bind_model_service(self, service):
        if service["protocol"] != "anthropic":
            raise ValueError("Claude requires an Anthropic endpoint")
        if service.get("pdf_input") not in {"native", "local"}:
            raise ValueError("Claude requires the preflight PDF input capability")
        self._pdf_input = service["pdf_input"]
        if "native_model_settings" in service:
            from harbor_cua.claude_model import ClaudeModelSettings

            self._native_model_settings = ClaudeModelSettings.parse(
                json.loads(service["native_model_settings"])
            )
        self._extra_env.update(
            ANTHROPIC_BASE_URL=service["base_url"],
            ANTHROPIC_API_KEY=service["api_key"],
            ANTHROPIC_AUTH_TOKEN=service["api_key"],
        )
        # v3.6 F-3: the client (and its system prompt) names the upstream
        # model; the gateway maps it back to the bound platform alias.
        self._visible_model = service.get("visible_model") or None

    async def _native_settings(self, environment, settings):
        if getattr(self, "_pdf_input", None) not in {"native", "local"}:
            raise ValueError("Claude PDF input capability was not bound")
        if self._pdf_input == "native":
            return settings
        if settings and not settings.lstrip().startswith("{"):
            # SDK settings accepts a guest path as well as inline JSON. Read it
            # inside the computer, with the same user and cwd as the native CLI.
            script = (
                "import json,pathlib,sys;"
                "print(json.dumps(json.loads(pathlib.Path(sys.argv[1]).expanduser().read_text())))"
            )
            result = await self.exec_as_agent(
                environment,
                "/usr/bin/python3 -c "
                + shlex.quote(script)
                + " "
                + shlex.quote(settings),
                cwd=self._working_directory,
            )
            if result.return_code != 0:
                raise ValueError("Cannot read native Claude settings from the computer")
            settings = result.stdout
        value = json.loads(settings) if settings else {}
        if not isinstance(value, dict):
            raise ValueError("Native Claude settings must be a JSON object")
        hooks = value.setdefault("hooks", {}).setdefault("PreToolUse", [])
        # This ordinary user hook must not open a protected controller source.
        # Its self-contained standard-library program is part of native settings,
        # just like any user-configured command hook.
        guard = files("harbor_cua").joinpath("pdf_read_guard.py").read_text()
        hooks.append(
            {
                "matcher": "Read",
                "hooks": [
                    {
                        "type": "command",
                        "command": shlex.join(["/usr/bin/python3", "-c", guard]),
                        "timeout": 10,
                    }
                ],
            }
        )
        return json.dumps(value)

    def supported_interfaces(self):
        return frozenset({"gui", "cli"})

    def runtime_capabilities(self):
        capabilities = {
            COMPUTER_SHELL,
            ORDINARY_SLEEP,
            TRAJECTORY_SYNC,
            EXPLICIT_FINAL_MESSAGE,
            NATIVE_USER_INPUT,
            SYNC_ASK_USER,
        }
        if any(server.name == "cua-desktop" for server in self.mcp_servers):
            capabilities.update({COMPUTER_CUA, APP_GUI})
        if any(server.name != "cua-desktop" for server in self.mcp_servers):
            capabilities.add(APP_MCP)
        if self.model_service_config():
            capabilities.add(SHARED_MODEL_SERVICE)
        return frozenset(capabilities)

    def live_artifacts(self):
        return (
            LiveArtifact(
                remote_path=self.native_transport_root + "/stdout.jsonl",
                local_name="claude-code.events.jsonl",
                jsonl=True,
            ),
            LiveArtifact(
                remote_path=self.native_transport_root + "/stdout.timing.jsonl",
                local_name="claude-code.events.timing.jsonl",
                jsonl=True,
            ),
            LiveArtifact(
                remote_path=self.native_transport_root + "/stderr.txt",
                local_name="claude-code.stderr.txt",
                jsonl=False,
            ),
        )

    def sync_observations(self):
        if not hasattr(self, "_observation_reader"):
            self._observation_reader = ClaudeObservationReader(
                self.logs_dir, complete_on_result=False
            )
        if not hasattr(self, "_trajectory_state"):
            self._trajectory_state = TrajectoryState()
        self._observation_reader.sync()
        if self.model_name and self._version:
            write_trajectory(
                self.logs_dir,
                harness="claude-code",
                version=self._version,
                model=self.model_name,
                state=self._trajectory_state,
            )

    async def run(self, instruction, environment, context):
        self._episode_completion = None
        self._episode_world_time_ns = None
        await super().run(instruction, environment, context)
        if (
            self._native_transport is not None
            and self._native_transport.exit_receipt is not None
        ):
            self._episode_world_time_ns = (
                self._native_transport.exit_receipt.world_time_ns
            )
        event = await self._final_result_event(environment)
        if event.get("subtype") == "success" and event.get("is_error") is False:
            message = event.get("result")
            if not isinstance(message, str) or not message.strip():
                raise RuntimeError("CUA episode ended without a final message")
            self._episode_completion = {
                "event_id": "cua:episode-complete:" + event["session_id"],
                "kind": "run_complete",
                "data": {"message": message},
                "observed_at": world_iso(self._episode_world_time_ns),
                "host_observed_at": datetime.now(UTC).isoformat(),
            }
            final_path = self.logs_dir / AGENT_FINAL_MESSAGE_FILENAME
            if final_path.exists():
                delivered, _ = load_agent_final_message(final_path)
                if delivered != message:
                    raise ValueError("native terminal delivery changed after commit")
            else:
                deliver_agent_final_message(final_path, message)
            # I-11: the terminal result is committed; freeze verifier evidence now.
            await self.signal_native_terminal()

    def finalize_observations(self):
        # The controller has stopped readers and drained the append-only stream.
        # A result from an earlier resumed turn never seals this episode.
        self.sync_observations()
        self._observation_reader.sync(final=True)
        completion = getattr(self, "_episode_completion", None)
        if completion is not None:
            self._observation_reader.writer.append(**completion)
            self.sync_observations()

    def populate_context_post_run(self, context):
        self.sync_observations()
        event = self._native_result
        if event is None:
            return
        results = self._native_results
        usage = {
            key: sum((result.get("usage") or {}).get(key, 0) for result in results)
            for key in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
                "output_tokens",
            )
        }
        context.cost_usd = event.get("total_cost_usd")
        context.n_input_tokens = sum(
            usage[key]
            for key in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        )
        context.n_cache_tokens = (
            usage["cache_read_input_tokens"] + usage["cache_creation_input_tokens"]
        )
        context.n_output_tokens = usage.get("output_tokens", 0)
        context.metadata = {
            **(context.metadata or {}),
            "cua_native_session_id": self._native_session_id,
            "cua_execution": "native-sdk-stdio",
        }
