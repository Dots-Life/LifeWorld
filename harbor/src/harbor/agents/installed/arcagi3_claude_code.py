import shlex
from typing import Any

from harbor.agents.installed.base import CliFlag
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.agent.name import AgentName


class ArcAgi3ClaudeCode(ClaudeCode):
    """Claude Code agent for ARC-AGI-3 RL training.

    Differences from ClaudeCode:
    - Additional --resume CLI flag for context resume across curriculum slots
    - When the replayed session carries a deferred-tool marker, resume runs
      WITHOUT ``--print -- {instruction}`` so CC continues purely from the
      marker instead of getting the original prompt re-injected as a fresh
      user message (which pollutes context with a duplicate prompt +
      "Continue from where you left off." / "No response requested.").
    """

    # Set per-run in run(); class defaults keep exec_as_agent safe during
    # install/setup (which also call exec_as_agent, but never with --print).
    _resume_no_print: bool = False
    _resume_instruction: str = ""

    # On resume, the full ARC prompt (~8KB) is already in the replayed history,
    # so re-injecting it as a fresh user message is pure duplication and its
    # "start by observing" wording is stale mid-game. A one-word prompt is
    # enough to trigger CC's next generation (verified on CC 2.1.168: empty
    # prompt crashes EXIT=1, "Continue." runs clean). The prompt only triggers;
    # it does not need to re-teach the rules.
    _RESUME_INSTRUCTION = "Continue."

    CLI_FLAGS = ClaudeCode.CLI_FLAGS + [
        CliFlag(
            "resume",
            cli="--resume",
            type="str",
        ),
    ]

    @staticmethod
    def name() -> str:
        return AgentName.ARCAGI3_CLAUDE_CODE.value

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        # Context resume: 环境 resume(game server + workspace)由 _replay_checkpoint
        # 完成并把截断的 session 上传到 sandbox，同时把 session_id 存到 _replay_session_id。
        # 这里把它接到 claude --resume，让 slot>0 的 trial 带着完整对话历史续跑，
        # 而不是空历史重新理解一个已进行到中途的游戏。
        kwargs = getattr(environment, "_kwargs", {})
        replay_session_id = kwargs.get("_replay_session_id")
        if replay_session_id:
            self._resolved_flags["resume"] = replay_session_id
            # On resume the history already carries the full prompt; collapse the
            # re-injected instruction to a one-word trigger to avoid an 8KB
            # duplicate with stale "start by observing" wording.
            instruction = self._RESUME_INSTRUCTION

        # _resume_no_print 由 _replay_checkpoint 仅在「truncated session 末尾真的
        # 追加了 deferred-tool marker」时才置 True。有 marker → CC 靠 marker 自动
        # 续跑那个悬空 tool call，无需 prompt；此时把 --print -- {instruction} 删掉。
        # 无 marker(如 max_turns 干净收尾的 session)→ 保持 --print，否则
        # claude --resume 拿不到新 user message 会秒退 NonZeroAgentExitCodeError。
        self._resume_no_print = bool(kwargs.get("_resume_no_print"))
        self._resume_instruction = instruction

        await super().run(instruction, environment, context)

    async def exec_as_agent(
        self,
        environment: BaseEnvironment,
        command: str,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout_sec: int | None = None,
    ) -> Any:
        if self._resume_no_print and command and "--print -- " in command:
            # 基类命令形如: claude ... {extra_flags}--print -- {escaped} </dev/null > ...
            # extra_flags 以空格结尾，故删掉整段 "--print -- {escaped} " 后为
            # claude ... --resume SID </dev/null > ...，重定向/日志保持不变。
            marker = f"--print -- {shlex.quote(self._resume_instruction)} "
            if marker in command:
                command = command.replace(marker, "", 1)
        return await super().exec_as_agent(
            environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec
        )
