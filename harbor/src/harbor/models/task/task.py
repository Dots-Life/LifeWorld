import hashlib
import re
from pathlib import Path

from harbor.models.task.config import AgentConfig as TaskAgentConfig
from harbor.models.task.config import EnvironmentConfig as TaskEnvironmentConfig
from harbor.models.task.config import TaskConfig
from harbor.models.task.config import VerifierConfig as TaskVerifierConfig
from harbor.models.task.paths import TaskPaths

# Matches canary lines: HTML comments (<!-- ...canary... -->) or hash comments (# ...canary...)
_CANARY_LINE_RE = re.compile(r"^(<!--.*canary.*-->|#.*canary.*)$", re.IGNORECASE)


def strip_canary(text: str) -> str:
    """Strip canary marker lines from the beginning of instruction text.

    Canary strings are data-provenance markers embedded in benchmark files to prevent
    training-data contamination. They should not be shown to agents. This function
    removes leading lines that match common canary comment formats (HTML comments or
    hash comments containing the word "canary"), plus any blank lines that follow.
    """
    lines = text.split("\n")
    idx = 0
    # Remove leading canary comment lines
    while idx < len(lines) and _CANARY_LINE_RE.match(lines[idx].strip()):
        idx += 1
    # Remove any blank lines immediately after the canary block
    while idx < len(lines) and lines[idx].strip() == "":
        idx += 1
    return "\n".join(lines[idx:])


class InlineTaskPaths:
    """Minimal paths object for inline tasks, compatible with TaskPaths interface."""

    def __init__(
        self, tests_dir: Path | None = None, build_context: Path | None = None
    ):
        self._tests_dir = Path(tests_dir).resolve() if tests_dir else None
        self._build_context = Path(build_context).resolve() if build_context else None
        self.task_dir = self._tests_dir.parent if self._tests_dir else Path("/dev/null")

    @property
    def tests_dir(self) -> Path:
        if self._tests_dir is None:
            raise FileNotFoundError("Inline task has no tests_dir configured.")
        return self._tests_dir

    @property
    def test_path(self) -> Path:
        return self.tests_dir / "test.sh"

    @property
    def environment_dir(self) -> Path:
        if self._build_context is not None:
            return self._build_context
        # Inline tasks 直接指定镜像时，环境目录会返回/dev/null
        # 导致无法正确解析skills和memory的路径，从而上传失败
        # 所以需要打补丁
        if self._tests_dir is not None:
            return self.task_dir / "environment"
        return Path("/dev/null")

    @property
    def instruction_path(self) -> Path:
        raise NotImplementedError("Inline tasks do not have an instruction file.")

    @property
    def config_path(self) -> Path:
        raise NotImplementedError("Inline tasks do not have a config file.")

    @property
    def solution_dir(self) -> Path:
        raise NotImplementedError("Inline tasks do not have a solution directory.")

    def is_valid(self, disable_verification: bool = False) -> bool:
        if disable_verification:
            return True
        return self._tests_dir is not None and self.test_path.exists()


class Task:
    """
    Represents a task with the following directory structure:

    ├── instruction.md
    ├── task.toml
    ├── environment/
    │   ├── [docker-compose.yaml | Dockerfile | singularity-compose.yaml | etc.]
    │   └── ...
    ├── solution/         # copied to container @ /solution by OracleAgent
    │   ├── solve.sh
    │   └── ...
    └── tests/            # copied to container @ /tests by Evaluator
        ├── test.sh
        └── ...
    """

    def __init__(self, task_dir: Path | str):
        """
        Initialize a Task from a directory path.

        Args:
            task_dir: Path to the task directory
        """
        self._task_dir = Path(task_dir).resolve()
        self.paths = TaskPaths(self._task_dir)
        self.instruction = strip_canary(self.paths.instruction_path.read_text())
        self.config = TaskConfig.model_validate_toml(self.paths.config_path.read_text())
        if self.config.task is not None:
            self.name = self.config.task.name
        else:
            self.name = self.paths.task_dir.name

    @classmethod
    def from_inline(
        cls,
        task_id: str,
        instruction: str,
        docker_image: str = "",
        build_context: Path | str | None = None,
        tests_dir: Path | str | None = None,
        cpus: int = 1,
        memory_mb: int = 2048,
        storage_mb: int = 10240,
        agent_timeout_sec: float | None = None,
        verifier_timeout_sec: float = 600.0,
        build_timeout_sec: float = 600.0,
        metadata: dict | None = None,
    ) -> "Task":
        """Construct a Task from inline data without reading from disk.

        image and build_context are mutually exclusive; image takes priority.
        """
        task = object.__new__(cls)
        task._task_dir = None
        task.name = task_id
        task.instruction = strip_canary(instruction)
        task.paths = InlineTaskPaths(
            tests_dir=Path(tests_dir) if tests_dir else None,
            build_context=Path(build_context)
            if build_context and not docker_image
            else None,
        )

        task.config = TaskConfig(
            environment=TaskEnvironmentConfig(
                docker_image=docker_image or None,
                cpus=cpus,
                memory_mb=memory_mb,
                storage_mb=storage_mb,
                build_timeout_sec=build_timeout_sec,
            ),
            agent=TaskAgentConfig(timeout_sec=agent_timeout_sec),
            verifier=TaskVerifierConfig(timeout_sec=verifier_timeout_sec),
            metadata=metadata or {},
        )
        return task

    @property
    def checksum(self) -> str:
        """Generate a deterministic hash for the task based on its entire directory content."""
        if self._task_dir is None:
            return hashlib.sha256(
                f"{self.name}:{self.instruction}".encode()
            ).hexdigest()
        from dirhash import dirhash

        return dirhash(self._task_dir, "sha256")

    def load_hint(self, version: str) -> str | None:
        hint_path = self._task_dir / "hint" / f"{version}.md"
        if hint_path.exists():
            return hint_path.read_text()
        return None

    @property
    def task_dir(self) -> Path:
        """Public accessor for the task directory."""
        return self._task_dir

    @property
    def image_name(self) -> str:
        """Namespaced key for the sandbox image / ACR tag / LLM routing key.

        Prefixes the adapter (parent dir) so that same-basename instances from
        different adapters don't collide on a single `harbor-build-<name>:latest`
        (e.g. swepolybench vs swebench_multilingual both having `google__gson-2061`
        would otherwise share one ACR tag, first-writer-wins). `task_dir` is
        resolved in __init__, so `parent.name` is the true adapter even through
        `_subset`/`_subdataset` symlinks.
        """
        return f"{self.paths.task_dir.parent.name}__{self.name}"
