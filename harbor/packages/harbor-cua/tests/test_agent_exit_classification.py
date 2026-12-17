"""Exercise the actual generic run wrapper and CUA terminal classification together."""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.harness_profile import ClaudeHarnessProfile, HarnessToolPolicy

from harbor.agents.installed.base import (
    AgentAPIError,
    ModelProviderRefusalError,
    NonZeroAgentExitCodeError,
)
from harbor.agents.installed.claude_code import (
    DEFAULT_MODEL_REFUSAL_PATTERNS,
    ClaudeCode,
)
from harbor.environments.base import ExecResult
from harbor.models.agent.context import AgentContext
from harbor.models.environment_type import EnvironmentType

PROFILE = ClaudeHarnessProfile(
    profile_id="exit-test",
    cli_version="2.1.210",
    revision_factory=lambda: "test-revision",
    tool_policy=HarnessToolPolicy(None),
    working_directory="/tmp",
)


class _ShellEnvironment:
    """Map sandbox paths into a temp directory and execute the emitted shell."""

    default_user = None
    environment_dir = None

    @staticmethod
    def type():
        return EnvironmentType.NEXSANDBOX

    def __init__(self, root: Path, events: list[dict], return_code: int):
        self.root = root
        self.commands: list[str] = []
        self.uploads: list[str] = []
        self.bin = root / "bin"
        self.bin.mkdir(parents=True)
        (root / "home").mkdir()
        # Provide consistent prefix resolution without depending on host npm.
        npm = self.bin / "npm"
        npm.write_text(f"#!/bin/bash\nprintf '%s\\n' {shlex.quote(str(root))}\n")
        npm.chmod(0o755)
        claude = self.bin / "claude"
        log = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
        claude.write_text(
            "#!/bin/bash\n"
            "# Read the actual unlinked prompt descriptor before emitting output.\n"
            'test -n "$(cat)" || exit 90\n'
            f"printf '%s\\n' {shlex.quote(log)}\n"
            f"exit {return_code}\n"
        )
        claude.chmod(0o755)

    def _map(self, value) -> str:
        return (
            str(value)
            .replace("/logs/agent", str(self.root / "guest-agent"))
            .replace("/etc/claude-code", str(self.root / "guest-etc"))
        )

    async def exec(self, command, *, env=None, **kwargs):
        self.commands.append(command)
        result = await asyncio.to_thread(
            subprocess.run,
            ["/bin/bash", "-c", self._map(command)],
            env={
                "HOME": str(self.root / "home"),
                "PATH": f"{self.bin}:{os.defpath}",
                **{key: self._map(value) for key, value in (env or {}).items()},
            },
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return ExecResult(
            return_code=result.returncode, stdout=result.stdout, stderr=result.stderr
        )

    async def exec_capture_output(self, command, **kwargs):
        return await self.exec(command, **kwargs)

    async def upload_file(self, source, target):
        self.uploads.append(str(target))
        destination = Path(self._map(target))
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)

    async def download_file(self, source, target):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._map(source), target)


def _agent(tmp_path: Path, *, cua: bool, **kwargs):
    if cua:
        return CuaClaudeCode(
            logs_dir=tmp_path / "host-agent",
            harness_profile_import_path=f"{__name__}:PROFILE",
            **kwargs,
        )
    return ClaudeCode(logs_dir=tmp_path / "host-agent", **kwargs)


def _result(**kwargs):
    return {"type": "result", "subtype": "success", "result": "Task done", **kwargs}


@pytest.mark.unit
@pytest.mark.parametrize("cua", [False, True])
async def test_turn_limit_keeps_generic_exception_and_cua_scoreability(tmp_path, cua):
    environment = _ShellEnvironment(
        tmp_path,
        [_result(subtype="error_max_turns", terminal_reason="max_turns")],
        1,
    )
    agent = _agent(tmp_path, cua=cua)
    context = AgentContext(metadata={"existing": "retained"})
    if cua:
        await agent.run("task instruction", environment, context)
        assert context.metadata == {
            "existing": "retained",
            "cua_terminal_reason": "max_turns",
        }
        agent.populate_context_post_run(context)
        persisted = AgentContext.model_validate_json(context.model_dump_json())
        assert persisted.metadata == context.metadata
    else:
        with pytest.raises(NonZeroAgentExitCodeError, match="exit 1"):
            await agent.run("task instruction", environment, context)
        assert context.metadata == {"existing": "retained"}
    assert not (tmp_path / "guest-agent" / "sessions" / ".harbor-prompt").exists()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("event", "exception"),
    [
        (
            _result(terminal_reason="api_error", result="API Error: timeout"),
            AgentAPIError,
        ),
        (_result(), NonZeroAgentExitCodeError),
    ],
)
async def test_an_earlier_max_turns_event_never_masks_final_failure(
    tmp_path, event, exception
):
    environment = _ShellEnvironment(
        tmp_path,
        [_result(subtype="error_max_turns"), event],
        1,
    )
    with pytest.raises(exception):
        await _agent(tmp_path, cua=True).run(
            "task instruction", environment, AgentContext()
        )


@pytest.mark.unit
@pytest.mark.parametrize("cua", [False, True])
async def test_refusal_detection_is_explicit_in_cua_default(tmp_path, cua, monkeypatch):
    monkeypatch.delenv("HARBOR_MODEL_REFUSAL_PATTERNS", raising=False)
    environment = _ShellEnvironment(
        tmp_path, [_result(result=DEFAULT_MODEL_REFUSAL_PATTERNS)], 0
    )
    agent = _agent(tmp_path, cua=cua)
    if cua:
        with pytest.raises(ModelProviderRefusalError):
            await agent.run("task instruction", environment, AgentContext())
    else:
        await agent.run("task instruction", environment, AgentContext())
        assert not any(
            command.startswith("tail -c") for command in environment.commands
        )


@pytest.mark.unit
async def test_cua_endpoint_refusal_can_still_be_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("HARBOR_MODEL_REFUSAL_PATTERNS", raising=False)
    environment = _ShellEnvironment(
        tmp_path, [_result(result=DEFAULT_MODEL_REFUSAL_PATTERNS)], 0
    )
    await _agent(tmp_path, cua=True, refusal_patterns="").run(
        "task instruction", environment, AgentContext()
    )


@pytest.mark.unit
@pytest.mark.parametrize("explicit_memory", [False, True])
async def test_memory_placement_preserves_legacy_tasks_and_profile_memory(
    tmp_path, explicit_memory
):
    task_dir = tmp_path / "task"
    environment = _ShellEnvironment(tmp_path, [_result()], 0)
    environment.environment_dir = task_dir / "environment"
    memory = task_dir / "claude-code" / "CLAUDE.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("Task memory")
    kwargs = {"claude_md_path": memory} if explicit_memory else {}
    agent = _agent(tmp_path, cua=False, **kwargs)
    await agent.run("task instruction", environment, AgentContext())
    expected = (
        "/logs/agent/sessions/CLAUDE.md"
        if explicit_memory
        else "/etc/claude-code/CLAUDE.md"
    )
    assert expected in environment.uploads
    assert Path(environment._map(expected)).read_text() == "Task memory"


@pytest.mark.unit
async def test_later_success_does_not_keep_an_earlier_budget_reason(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first_environment = _ShellEnvironment(
        first, [_result(subtype="error_max_turns")], 1
    )
    second_environment = _ShellEnvironment(second, [_result()], 0)
    agent = _agent(tmp_path, cua=True)
    context = AgentContext(metadata={"existing": "retained"})
    await agent.run("first phase", first_environment, context)
    assert context.metadata["cua_terminal_reason"] == "max_turns"
    await agent.run("second phase", second_environment, context)
    assert context.metadata == {"existing": "retained"}


@pytest.mark.unit
async def test_native_run_does_not_export_node_timeout_patch(tmp_path):
    environment = _ShellEnvironment(tmp_path, [_result()], 0)
    executable = environment.bin / "claude"
    executable.write_text(
        executable.read_text().replace(
            "#!/bin/bash\n", '#!/bin/bash\ntest -z "${NODE_OPTIONS:-}" || exit 91\n'
        )
    )
    await _agent(tmp_path, cua=False, disable_timeout=True).run(
        "task instruction", environment, AgentContext()
    )


@pytest.mark.unit
async def test_cua_keeps_user_local_cli_for_probe_and_run(tmp_path):
    environment = _ShellEnvironment(tmp_path, [_result()], 0)
    local_cli = tmp_path / "home" / ".local" / "bin" / "claude"
    local_cli.parent.mkdir(parents=True)
    local_cli.write_text(
        environment.bin.joinpath("claude")
        .read_text()
        .replace(
            "#!/bin/bash\n",
            '#!/bin/bash\nif [ "${1:-}" = "--version" ]; then echo "2.1.210 (Claude Code)"; exit 0; fi\n',
        )
    )
    local_cli.chmod(0o755)
    # The global prefix resolved by npm has an older executable. It must not
    # override the CUA user-local binary, including when this test runs as root.
    (environment.bin / "claude").write_text(
        '#!/bin/bash\necho "0.0.1 (Claude Code)"\nexit 1\n'
    )
    agent = _agent(tmp_path, cua=True)
    assert await agent._preinstalled_claude_ok(environment)
    await agent._verify_installed_version(environment)
    await agent.run("task instruction", environment, AgentContext())


@pytest.mark.unit
@pytest.mark.parametrize("failure_point", ["setup", "clear_log", "launch"])
async def test_old_budget_result_cannot_mask_a_new_invocation_failure(
    tmp_path, failure_point
):
    class FailingEnvironment(_ShellEnvironment):
        fail = False

        async def exec(self, command, *, env=None, **kwargs):
            failing_command = {
                "setup": command.startswith(
                    "set -o pipefail; mkdir -p $CLAUDE_CONFIG_DIR/debug"
                ),
                "clear_log": command
                == "set -o pipefail; rm -f -- /logs/agent/claude-code.txt",
                "launch": "claude --verbose" in command,
            }[failure_point]
            if self.fail and failing_command:
                return ExecResult(
                    return_code=23,
                    stderr="Current invocation failed before Claude started",
                )
            return await super().exec(command, env=env, **kwargs)

    environment = FailingEnvironment(tmp_path, [_result(subtype="error_max_turns")], 1)
    agent = _agent(tmp_path, cua=True)
    context = AgentContext()
    await agent.run("first attempt", environment, context)
    assert context.metadata == {"cua_terminal_reason": "max_turns"}
    environment.fail = True
    with pytest.raises(NonZeroAgentExitCodeError, match="exit 23"):
        await agent.run("second attempt", environment, context)
    assert context.metadata is None
