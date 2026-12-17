import inspect
import json
import logging
import os
import shlex
import stat
import tempfile
from pathlib import Path

from harbor.environments.base import BaseEnvironment
from harbor.models.task.task import Task
from harbor.models.trial.paths import EnvironmentPaths, TrialPaths
from harbor.models.verifier.result import VerifierResult
from harbor.utils.env import resolve_env_vars
from harbor.utils.logger import logger as global_logger


class AddTestsDirError(Exception):
    pass


class VerifierOutputParseError(Exception):
    pass


class DownloadVerifierDirError(Exception):
    pass


class RewardFileNotFoundError(FileNotFoundError):
    pass


class RewardFileEmptyError(Exception):
    pass


class PyTestNotExecutedError(Exception):
    """test.sh wrote reward but pytest never executed (likely infra failure)."""


class VerifierExecutionError(Exception):
    """The task's test script exited unsuccessfully."""


class HostRewardMismatchError(Exception):
    """A task validator changed the authoritative host rewards."""


def _atomic_write_text(path: Path, content: str, *, staging_parent: Path) -> None:
    """Stage privately on the destination filesystem, then replace atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staging_parent.mkdir(parents=True, exist_ok=True)
    staging_dir: Path | None = None
    temporary_path: Path | None = None
    try:
        staging_dir = Path(
            tempfile.mkdtemp(prefix=".harbor-verifier-stage-", dir=staging_parent)
        )
        # mkdtemp creates 0700, but set it explicitly so the invariant survives
        # unusual platform defaults and is visible at the security boundary.
        staging_dir.chmod(0o700)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=staging_dir,
            prefix=f".{path.name}.",
            delete=False,
        ) as temporary_file:
            temporary_file.write(content)
            temporary_path = Path(temporary_file.name)
        temporary_path.chmod(0o644)
        os.replace(temporary_path, path)
        temporary_path = None
    except BaseException:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise
    finally:
        if staging_dir is not None:
            staging_dir.rmdir()


def _read_regular_text(path: Path) -> str:
    """Read one stable regular file descriptor without following a symlink."""
    # Opening a FIFO for reading can block before fstat, preventing even the
    # enclosing async verifier timeout from firing. Regular files ignore this.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise VerifierOutputParseError(
            f"Verifier output is not a readable regular file: {path}"
        ) from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise VerifierOutputParseError(
                f"Verifier output must be a regular file: {path}"
            )
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            return file.read().decode(errors="replace")
    finally:
        os.close(descriptor)


class Verifier:
    def __init__(
        self,
        task: Task,
        trial_paths: TrialPaths,
        environment: BaseEnvironment,
        override_env: dict[str, str] | None = None,
        logger: logging.Logger | None = None,
    ):
        self._task = task
        self._trial_paths = trial_paths
        self._environment = environment
        self._override_env: dict[str, str] = dict(override_env) if override_env else {}
        self._logger = (logger or global_logger).getChild(__name__)

    def _parse_reward_text(self) -> dict[str, float | int]:
        reward_text = _read_regular_text(self._trial_paths.reward_text_path)
        if not reward_text:
            raise RewardFileEmptyError(
                f"Reward file is empty at {self._trial_paths.reward_text_path}"
            )

        try:
            return {"reward": float(reward_text)}
        except (ValueError, TypeError) as e:
            raise VerifierOutputParseError(
                f"Failed to parse rewards from text file {
                    self._trial_paths.reward_text_path
                }"
            ) from e

    def _is_pytest_task(self) -> bool:
        test_sh = self._task.paths.test_path
        if not test_sh.exists():
            return False
        content = test_sh.read_text(errors="replace").lower()
        return "pytest" in content

    def _pytest_executed(self) -> bool:
        try:
            stdout = _read_regular_text(self._trial_paths.test_stdout_path)
        except VerifierOutputParseError:
            return False
        return "test session starts" in stdout

    def _parse_reward_json(self) -> dict[str, float | int]:
        reward_json = _read_regular_text(self._trial_paths.reward_json_path)
        if not reward_json:
            raise RewardFileEmptyError(
                f"Reward file is empty at {self._trial_paths.reward_json_path}"
            )

        try:
            return json.loads(reward_json)
        except (ValueError, TypeError) as e:
            raise VerifierOutputParseError(
                f"Failed to parse rewards from JSON file {
                    self._trial_paths.reward_json_path
                }"
            ) from e

    def _remove_local_reward_files(self) -> None:
        for path in (
            self._trial_paths.reward_text_path,
            self._trial_paths.reward_json_path,
        ):
            path.unlink(missing_ok=True)

    def _validate_host_rewards(self, rewards: object) -> dict[str, float | int]:
        """Apply the same contract to host rewards as to a reward file."""
        if not isinstance(rewards, dict):
            raise VerifierOutputParseError(
                f"Host verification must return a mapping of rewards, got "
                f"{rewards.__class__.__name__}"
            )
        if not rewards:
            raise RewardFileEmptyError("Host verification returned no rewards")
        validated: dict[str, float | int] = {}
        for name, value in rewards.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise VerifierOutputParseError(
                    f"Host verification reward {name!r} is not numeric: {value!r}"
                )
            validated[str(name)] = value
        return validated

    async def _verify_on_host(self, rewards: object, stdout: str) -> VerifierResult:
        """Own the artifacts for a host-verified trial.

        The environment only reports rewards; writing them in the canonical
        location stays here so every trial has the same verifier artifact layout
        regardless of where grading physically ran.
        """
        self._remove_local_reward_files()
        validated = self._validate_host_rewards(rewards)
        self._trial_paths.verifier_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self._trial_paths.test_stdout_path,
            stdout,
            staging_parent=self._trial_paths.trial_dir,
        )
        _atomic_write_text(
            self._trial_paths.reward_json_path,
            json.dumps(validated, indent=2, sort_keys=True) + "\n",
            staging_parent=self._trial_paths.trial_dir,
        )
        return VerifierResult(rewards=validated)

    async def _verify_on_host_with_task_tests(
        self, rewards: object, stdout: str
    ) -> VerifierResult:
        """Run task tests as a validator for an authoritative host result.

        The host evaluator remains the only scoring source. The task receives a
        validated, read-only result after its tests directory is uploaded and may
        only reproduce that result. A non-zero exit or any reward mismatch fails
        closed.
        """
        self._remove_local_reward_files()
        validated = self._validate_host_rewards(rewards)
        self._trial_paths.verifier_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self._trial_paths.host_verification_path,
            json.dumps(
                {"schema_version": 1, "rewards": validated},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            staging_parent=self._trial_paths.trial_dir,
        )
        _atomic_write_text(
            self._trial_paths.host_verification_stdout_path,
            stdout,
            staging_parent=self._trial_paths.trial_dir,
        )

        try:
            test_rewards = self._validate_host_rewards(
                await self._run_task_tests(
                    host_verification_path=self._trial_paths.host_verification_path
                )
            )
        except BaseException:
            self._remove_local_reward_files()
            raise
        if test_rewards != validated:
            self._remove_local_reward_files()
            raise HostRewardMismatchError(
                "Task tests did not reproduce the authoritative host rewards: "
                f"host={validated!r}, tests={test_rewards!r}"
            )

        # Persist the authoritative mapping, rather than trusting serialization
        # chosen by task code, after the validator has proved exact equality.
        self._trial_paths.reward_text_path.unlink(missing_ok=True)
        _atomic_write_text(
            self._trial_paths.reward_json_path,
            json.dumps(validated, indent=2, sort_keys=True) + "\n",
            staging_parent=self._trial_paths.trial_dir,
        )
        return VerifierResult(rewards=validated)

    async def verify(self) -> VerifierResult:
        """
        Grades the agents performance based on the environment.
        Returns:
            (VerifierResult): The result of the verifier.
        """
        self._remove_local_reward_files()
        verifier_env = self._resolve_verifier_env()
        try:
            host_verification = await self._environment.run_host_verification(
                verifier_env=verifier_env
            )
            if host_verification is not None:
                if host_verification.validate_with_task_tests:
                    return await self._verify_on_host_with_task_tests(
                        host_verification.rewards, host_verification.stdout
                    )
                return await self._verify_on_host(
                    host_verification.rewards, host_verification.stdout
                )

            rewards = await self._run_task_tests(verifier_env=verifier_env)
        except BaseException:
            self._remove_local_reward_files()
            raise
        return VerifierResult(rewards=rewards)

    def _resolve_verifier_env(self) -> dict[str, str]:
        merged = {**self._task.config.verifier.env, **self._override_env}
        if not merged:
            return {}
        for key in merged:
            if "api_key" in key.lower():
                self._logger.debug(
                    "The verifier.env contains an API key; verifier execution may incur costs."
                )
        return resolve_env_vars(merged)

    async def _run_task_tests(
        self,
        *,
        host_verification_path: Path | None = None,
        verifier_env: dict[str, str] | None = None,
    ) -> dict[str, float | int]:
        """Upload and execute a task's tests, returning their reward output."""
        self._remove_local_reward_files()
        self._trial_paths.test_stdout_path.unlink(missing_ok=True)

        try:
            await self._environment.upload_dir(
                source_dir=self._task.paths.tests_dir,
                target_dir="/tests",
            )
        except Exception as e:
            raise AddTestsDirError(
                "Failed to add tests directory to environment."
            ) from e

        if host_verification_path is not None:
            try:
                # Upload after /tests so the exported task cannot shadow this
                # per-trial input with a file from its source directory.
                await self._environment.upload_file(
                    source_path=host_verification_path,
                    target_path=str(EnvironmentPaths.host_verification_path),
                )
                make_file_read_only = getattr(
                    self._environment, "make_file_read_only", None
                )
                if not inspect.iscoroutinefunction(make_file_read_only):
                    chmod_result = await self._environment.exec(
                        f"chmod 0444 {
                            shlex.quote(str(EnvironmentPaths.host_verification_path))
                        }",
                        user="root",
                    )
                else:
                    chmod_result = await make_file_read_only(
                        str(EnvironmentPaths.host_verification_path)
                    )
                if chmod_result.return_code != 0:
                    raise VerifierExecutionError(
                        "Failed to make the host-verification input read-only"
                    )
            except VerifierExecutionError:
                raise
            except Exception as e:
                raise AddTestsDirError(
                    "Failed to add host-verification input to environment."
                ) from e

        # A host-result validator only reproduces an authoritative score and
        # must never receive evaluator credentials. Traditional guest verifiers
        # receive the already-resolved call-scoped mapping from ``verify``.
        env = None if host_verification_path is not None else (verifier_env or None)

        test_script_path = str(
            EnvironmentPaths.tests_dir
            / self._task.paths.test_path.relative_to(
                self._task.paths.tests_dir
            ).as_posix()
        )
        test_stdout_path = str(
            EnvironmentPaths.verifier_dir
            / self._trial_paths.test_stdout_path.relative_to(
                self._trial_paths.verifier_dir
            ).as_posix()
        )
        reward_text_path = str(EnvironmentPaths.reward_text_path)
        reward_json_path = str(EnvironmentPaths.reward_json_path)
        verify_result = await self._environment.run_task_test(
            test_script_path=test_script_path,
            test_stdout_path=test_stdout_path,
            reward_text_path=reward_text_path,
            reward_json_path=reward_json_path,
            host_verification_path=(
                str(EnvironmentPaths.host_verification_path)
                if host_verification_path is not None
                else None
            ),
            env=env,
            user=self._task.config.verifier.user,
        )

        if not self._environment.is_mounted:
            try:
                await self._environment.download_dir(
                    source_dir=str(EnvironmentPaths.verifier_dir),
                    target_dir=self._trial_paths.verifier_dir,
                )
            except Exception as e:
                raise DownloadVerifierDirError(
                    "Failed to download verifier directory from environment"
                ) from e

        if verify_result.return_code != 0:
            if self._is_pytest_task() and not self._pytest_executed():
                self._remove_local_reward_files()
                raise PyTestNotExecutedError(
                    "test.sh uses pytest but pytest never executed. "
                    f"See {self._trial_paths.test_stdout_path} for details."
                )
            # Guest tests may deliberately write reward=0 and exit nonzero for
            # an incorrect answer. A host-result validator must instead succeed
            # before its independently computed reward is trusted.
            if host_verification_path is not None:
                self._remove_local_reward_files()
                raise VerifierExecutionError(
                    f"test.sh exited with status {verify_result.return_code}. "
                    f"See {self._trial_paths.test_stdout_path} for details."
                )

        if self._trial_paths.reward_text_path.exists():
            rewards = self._parse_reward_text()
        elif self._trial_paths.reward_json_path.exists():
            rewards = self._parse_reward_json()
        else:
            raise RewardFileNotFoundError(
                f"No reward file found at {self._trial_paths.reward_text_path} or {
                    self._trial_paths.reward_json_path
                }"
            )

        return rewards
