import logging
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import MCPServerConfig
from harbor.models.trial.result import AgentInfo, ModelInfo
from harbor.utils.logger import logger as global_logger


@dataclass(frozen=True)
class LiveArtifact:
    remote_path: str
    local_name: str
    jsonl: bool = False
    observed_times_local_name: str | None = None


class BaseAgent(ABC):
    logs_dir: Path
    model_name: str | None
    logger: logging.Logger

    # Whether agent supports Harbor's trajectory format (ATIF)
    # Subclasses should override this class variable to indicate ATIF support
    SUPPORTS_ATIF: bool = False
    CONTROLLER_OWNED_LOGS: bool = False

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        logger: logging.Logger | None = None,
        mcp_servers: (
            list[MCPServerConfig] | None
        ) = None,  # MCP servers from task config; see setup()/run() for usage
        skills_dir: str | None = None,  # Skills directory path in the environment
        memory_dir: str | None = None,  # Memory directory path in the environment
        *args,
        **kwargs,
    ):
        self.logs_dir = logs_dir
        self.model_name = model_name
        self.logger = (logger or global_logger).getChild(__name__)
        self.mcp_servers = mcp_servers or []
        self.skills_dir = skills_dir
        self.memory_dir = memory_dir
        self._bound_runtime_capabilities: frozenset[str] = frozenset()
        self._runtime_capabilities_bound = False

        self._init_model_info()

    def _init_model_info(self):
        self._parsed_model_provider = None
        self._parsed_model_name = None

        if self.model_name is None:
            return

        if "/" in self.model_name:
            self._parsed_model_provider, self._parsed_model_name = (
                self.model_name.split("/", maxsplit=1)
            )
            return

        self._parsed_model_name = self.model_name

    def sync_observations(self) -> None:
        """Publish controller-owned, harness-neutral visible observations."""
        return None

    def finalize_observations(self) -> None:
        """Seal observations after the native artifact stream has been drained.

        Trial calls this once after execution and live observation workers stop.
        A harness turn result need not mean that its episode has ended.
        """
        return None

    def live_artifacts(self) -> tuple[LiveArtifact, ...]:
        """Remote files that Harbor should mirror while the agent is running."""
        return ()

    def model_service_config(self) -> dict[str, str] | None:
        """Evaluator-only upstream model config for isolated simulators."""
        return None

    def bind_model_service(self, service: dict[str, str]) -> None:
        raise ValueError(f"{self.name()} has no model-service binding implementation")

    def runtime_capabilities(self) -> frozenset[str]:
        """Capabilities this concrete agent can truthfully provide right now."""
        return frozenset()

    def supported_interfaces(self) -> frozenset[str]:
        """Product surfaces this agent has been certified to drive.

        Empty by default: an agent that has not said which surfaces it was tested
        on has not been certified for any. Onboarding a new agent means running it
        and then declaring the result, not inheriting a permissive default.
        """
        return frozenset()

    def bind_runtime_capabilities(self, capabilities: frozenset[str]) -> None:
        """Bind the agent role from the controller-resolved Run Plan once."""
        if self._runtime_capabilities_bound:
            raise RuntimeError("agent runtime capabilities were already bound")
        self._bound_runtime_capabilities = capabilities
        self._runtime_capabilities_bound = True

    def runtime_capability_is_bound(self, capability: str) -> bool:
        return capability in self._bound_runtime_capabilities

    def to_agent_info(self) -> AgentInfo:
        return AgentInfo(
            name=self.name(),
            version=self.version() or "unknown",
            model_info=(
                ModelInfo(
                    name=self._parsed_model_name, provider=self._parsed_model_provider
                )
                if self._parsed_model_name and self._parsed_model_provider
                else None
            ),
        )

    @staticmethod
    @abstractmethod
    def name() -> str:
        """The name of the agent."""

    @abstractmethod
    def version(self) -> str | None:
        """The version of the agent."""

    @classmethod
    def import_path(cls) -> str:
        """
        The import path of the agent. Formatted as 'some.import.path:AgentClass'.
        """
        return f"{cls.__module__}:{cls.__name__}"

    async def presetup(self, environment: BaseEnvironment) -> None:
        """
        Called before setup().
        Override this method if the agent needs to run any commands before setup
        E.g. to switch pip/apt sources, install system dependencies, etc. that are required for setup or run.
        """

    @staticmethod
    def _find_switch_mirror_script() -> Path | None:
        """Locate the ``scripts/switch-mirror.sh`` helper in the harbor repo.

        Returns the first existing candidate path, or ``None`` if not found.
        """
        candidates = [
            Path(__file__).resolve().parents[3] / "scripts" / "switch-mirror.sh",
            Path.cwd() / "scripts" / "switch-mirror.sh",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    async def _run_switch_mirror(self, environment: BaseEnvironment) -> None:
        """Upload and run ``scripts/switch-mirror.sh`` in the environment.

        Switches apt/apk/yum/pip mirrors to faster sources. Runs as root since
        the script edits system package source files. No-op if the script is
        not found.
        """
        script_path = self._find_switch_mirror_script()
        if script_path is None:
            self.logger.debug("switch-mirror.sh not found; skipping mirror switch.")
            return

        target_path = "/tmp/switch-mirror.sh"
        await environment.upload_file(script_path, target_path)
        result = await environment.exec(
            command=f"bash {shlex.quote(target_path)}",
            user="root",
            timeout_sec=300,
        )
        if result.return_code != 0:
            self.logger.warning(
                f"switch-mirror.sh exited with code {result.return_code}: "
                f"{result.stderr or result.stdout}"
            )
        else:
            self.logger.info("Ran switch-mirror.sh to switch package mirrors.")

    @abstractmethod
    async def setup(self, environment: BaseEnvironment) -> None:
        """
        Run commands to setup the agent & its tools.

        This is a good place to register the MCP servers in ``self.mcp_servers`` with
        the agent (e.g. by creating a .mcp.json file) and copy skills from
        ``self.skills_dir`` to the agent's expected location.

        The user the agent should run as is set on ``environment.default_user`` by
        the orchestrator before this method is called.

        Args:
            environment: The environment in which to setup the agent.
        """

    @abstractmethod
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        """
        Runs the agent in the environment. Be sure to populate the context with the
        results of the agent execution. Ideally, populate the context as the agent
        executes in case of a timeout or other error.

        If necessary, register the MCP servers in ``self.mcp_servers`` with
        the agent (e.g. by creating a .mcp.json file) and copy skills from
        ``self.skills_dir`` to the agent's expected location.

        The user the agent should run as is set on ``environment.default_user`` by
        the orchestrator before this method is called.  Any call to
        ``environment.exec`` that does not pass an explicit ``user`` argument will
        automatically run as that user.

        Args:
            instruction: The task instruction.
            environment: The environment in which to complete the task.
            context: The context to populate with the results of the agent execution.
        """
