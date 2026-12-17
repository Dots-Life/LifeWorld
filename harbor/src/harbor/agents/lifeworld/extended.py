"""LifeWorld bindings for the pinned OpenClaw Gateway and DSH JSON-RPC host."""

import hashlib
import json
from pathlib import Path
import secrets
import shlex

import harbor_cua
from harbor.agents.installed.base import BaseInstalledAgent
from harbor_cua.model_budget import PROVIDER_ID, dsh_token_budget
from harbor_cua.native_conversation import run_native_conversation
from harbor_cua.native_setup import native_source_check, native_launch_argv
from harbor_cua.persistent_session import PersistentRuntimeSession
from harbor_cua.stdio_transport import RemoteStdioTransport

from .configuration import validate_token_limits
from .extended_configuration import (
    CLIENT_ROOT,
    CLIENTS,
    mcp_config,
    runtime_configuration,
)
from .native_profile import NativeWorldProfile
from .turn_protocol import TURN_INSTRUCTIONS
from harbor_cua.guest_paths import agent_path, session_root


class PersistentRuntimeAgent(BaseInstalledAgent):
    HARNESS: str
    _model_token_limits: dict[str, int]
    NATIVE_TURN_PROTOCOL = None

    def __init__(
        self,
        *args,
        working_directory=None,
        config_directory=None,
        context_window=None,
        max_tokens=None,
        **kwargs,
    ):
        self._model_capabilities = {}
        self._working_directory = working_directory
        self._config_directory = config_directory
        if any(
            value is not None and (type(value) is not int or value <= 0)
            for value in (context_window, max_tokens)
        ) or (
            max_tokens is not None
            and context_window is not None
            and max_tokens >= context_window
        ):
            raise ValueError("native model limits must be positive and fit the context")
        self._context_window, self._max_tokens = context_window, max_tokens
        super().__init__(*args, **kwargs)
        servers = mcp_config(self.mcp_servers)
        if self.HARNESS == "dsh" and "desktop-contact" in servers:
            raise ValueError(
                "DSH desktop-contact MCP name is reserved for user questions"
            )
        self.native_transport_root = session_root(
            hashlib.sha256(str(self.logs_dir).encode()).hexdigest()[:32]
        )
        self._native_transport = None

    @classmethod
    def name(cls):
        return cls.HARNESS

    async def setup(self, environment):
        await super().setup(environment)
        service = self.model_service_config()
        if service is None or not self._working_directory or not self._config_directory:
            raise ValueError(
                "native runtime requires a scoped model and bound guest directories"
            )
        if not self._model_capabilities:
            raise ValueError(
                "OpenClaw/DSH requires explicit model serialization capabilities"
            )
        limits = validate_token_limits(self._model_token_limits)
        context_window = self._context_window or limits["context_window"]
        max_tokens = self._max_tokens or limits["max_output_tokens"]
        if (
            context_window > limits["context_window"]
            or max_tokens > limits["max_output_tokens"]
            or max_tokens >= context_window
        ):
            raise ValueError("native model overrides exceed the declared token limits")
        vision = self._model_capabilities.get("supports_vision") is True
        if (
            any(server.name == "cua-desktop" for server in self.mcp_servers)
            and not vision
        ):
            raise ValueError(
                "desktop screenshots require a verified image-capable model"
            )
        clients = Path(harbor_cua.__file__).parent
        checks = [
            native_source_check(clients / name, CLIENT_ROOT + "/" + name, owner="root")
            for name in CLIENTS
        ]
        commands = []
        package = (
            "openclaw"
            if self.HARNESS == "openclaw"
            else "@deepseek-ai/dsh-sdk-jsonrpc-server"
        )
        manifest = agent_path(self.HARNESS, "node_modules", package, "package.json")
        check = (
            "import json,hashlib;from pathlib import Path; p=Path("
            + repr(manifest)
            + "); assert p.stat().st_uid==0 and not p.stat().st_mode&0o022; assert json.loads(p.read_text())['version']=="
            + repr(self._version)
        )
        if self.HARNESS == "openclaw":
            check += (
                "; q=Path("
                + repr(
                    agent_path(
                        "openclaw",
                        "node_modules/openclaw/dist/heartbeat-runner-CInrztfM.js",
                    )
                )
                + "); "
                "assert q.stat().st_uid==0 and not q.stat().st_mode&0o022; "
                "assert hashlib.sha256(q.read_bytes()).hexdigest()=='2070f2a1330bd9a5cf81152fb96d409979f3248be357c85b24565978b178931e'"
            )
        checks.append(check)
        token = secrets.token_urlsafe(32)
        native = runtime_configuration(
            self.HARNESS,
            model=self._client_model(),
            base_url=service["base_url"],
            cwd=self._working_directory,
            directory=self._config_directory,
            servers=self.mcp_servers,
            vision=vision,
            gateway_token=token,
            system_instructions=TURN_INSTRUCTIONS,
            context_window=context_window,
            max_tokens=max_tokens,
        )
        config_file = self._config_directory + "/runtime.json"
        launch_file = self._config_directory + "/launch.json"
        launch_max_tokens = (
            dsh_token_budget(context_window, max_tokens)["max_output_tokens"]
            if self.HARNESS == "dsh"
            else max_tokens
        )
        launch = {
            "harness": self.HARNESS,
            "cwd": self._working_directory,
            "config_file": config_file,
            "model": self._client_model(),
            "provider": PROVIDER_ID,
            "max_tokens": launch_max_tokens,
            "gateway_token": token,
            "state_directory": self._config_directory + "/state",
        }
        commands.append("mkdir -p " + shlex.quote(self._config_directory))
        for file, value in ((config_file, native), (launch_file, launch)):
            commands.append(
                "printf %s "
                + shlex.quote(json.dumps(value))
                + " > "
                + shlex.quote(file)
            )
        # The primary process owns native bootstrap. Running separate guest
        # checks here can deadlock before that process crosses the barrier.
        self._launch_file = launch_file
        self._native_transport = RemoteStdioTransport(
            environment,
            argv=native_launch_argv(
                ["/usr/local/bin/node", CLIENT_ROOT + "/persistent_runtime_client.mjs"],
                commands,
                checks=checks,
            ),
            env={
                "DESKTOP_MODEL_API_KEY": service["api_key"],
                "DSH_HOME": self._config_directory + "/home",
            },
            cwd=self._working_directory,
            root=self.native_transport_root,
            process_user=environment.default_user,
        )
        await self._native_transport.prepare()

    async def run(self, instruction, environment, context):
        if self._native_transport is None:
            raise RuntimeError("native runtime setup was not completed")
        self._native_result = await run_native_conversation(
            PersistentRuntimeSession(
                self._native_transport,
                harness=self.HARNESS,
                environment=environment,
                launch_file=self._launch_file,
            ),
            environment,
            self.render_instruction(instruction),
            logs_dir=self.logs_dir,
            turn_protocol=self.NATIVE_TURN_PROTOCOL,
        )
        context.metadata = {
            **(context.metadata or {}),
            "native_harness": self.HARNESS,
            "native_session_id": self._native_result.session_id,
        }


class LifeWorldOpenClaw(NativeWorldProfile, PersistentRuntimeAgent):
    HARNESS = "openclaw"


class LifeWorldDSH(NativeWorldProfile, PersistentRuntimeAgent):
    HARNESS = "dsh"
