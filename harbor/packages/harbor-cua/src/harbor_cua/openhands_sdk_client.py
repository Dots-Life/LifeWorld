"""A persistent native OpenHands Conversation behind a standard-stream client."""

from __future__ import annotations

from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from uuid import UUID

_CLIENT_ROOT = Path(__file__).resolve().parent

# This asset can also be run directly from the source package during a native
# protocol check. Its sibling openhands.py is a Harbor adapter, not the SDK, so
# the client directory is never importable; siblings are loaded by exact path.
if sys.path and sys.path[0] == str(_CLIENT_ROOT):
    sys.path.pop(0)


def verify_terminal_correction():
    path = _CLIENT_ROOT / "openhands_terminal_patch.py"
    spec = importlib.util.spec_from_file_location("openhands_terminal_patch", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("OpenHands terminal correction is not installed")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.verify_or_apply(check=True)


def verify_model_correction():
    path = _CLIENT_ROOT / "openhands_model_patch.py"
    spec = importlib.util.spec_from_file_location("openhands_model_patch", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("OpenHands model correction is not installed")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.verify_or_apply(check=True)


_OUTPUT = sys.stdout
_OUTPUT_LOCK = threading.Lock()
_MCP_CONNECT_ATTEMPTS = 4
_MCP_CONNECT_RETRY_BASE_SEC = 2.0
_MCP_ALIAS_MAX_LENGTH = 64
_INVALID_MCP_ALIAS_CHARACTER = re.compile(r"[^a-zA-Z0-9_-]")


def emit(value):
    with _OUTPUT_LOCK:
        _OUTPUT.write(json.dumps(value, ensure_ascii=False) + "\n")
        _OUTPUT.flush()


def is_mcp_connection_failure(error: BaseException) -> bool:
    """Recognize the SDK's transient first-connect failure without its package."""
    cause = error
    while cause is not None:
        if (
            type(cause).__name__ == "MCPError"
            and str(cause).strip() == "MCP Connection Failure"
        ):
            return True
        cause = cause.__cause__
    return False


def normalize_mcp_server_name(name: str) -> str:
    """Return the provider-safe alias used in MCP function names."""
    if not isinstance(name, str) or not name:
        raise ValueError("OpenHands MCP server name must be a non-empty string")
    normalized = _INVALID_MCP_ALIAS_CHARACTER.sub("_", name)
    if len(normalized) > _MCP_ALIAS_MAX_LENGTH:
        digest = sha256(name.encode()).hexdigest()[:12]
        normalized = normalized[: _MCP_ALIAS_MAX_LENGTH - 13] + "_" + digest
    return normalized


def build_mcp_config(servers: list[dict]) -> dict:
    """Build OpenHands MCP config with provider-safe, collision-free aliases."""
    value = {}
    names = {}
    for server in servers:
        original_name = server["name"]
        alias = normalize_mcp_server_name(original_name)
        if alias in names:
            raise ValueError(
                "OpenHands MCP server aliases collide after normalization: "
                f"{names[alias]!r} and {original_name!r} -> {alias!r}"
            )
        names[alias] = original_name
        if server["transport"] == "stdio":
            value[alias] = {
                "command": server["command"],
                "args": server["args"],
            }
            if original_name in {"cua", "cua-desktop"}:
                # The SDK compares action *and observation* for loop detection.
                # A keyboard acknowledgement alone hides real focus changes.
                value[alias]["env"] = {"DESKTOP_KEY_SCREENSHOT": "1"}
        elif server["transport"] in {"streamable-http", "sse"}:
            value[alias] = {"url": server["url"]}
        else:
            raise ValueError("unsupported OpenHands MCP transport")
    return value


def send_message_with_mcp_retry(conversation, text, sender):
    """Retry only a pre-ready MCP connect, before the user message is committed."""
    for attempt in range(_MCP_CONNECT_ATTEMPTS):
        try:
            conversation.send_message(text, sender=sender)
            return
        except Exception as error:
            can_retry = (
                is_mcp_connection_failure(error)
                and getattr(conversation, "_agent_ready", True) is False
                and attempt + 1 < _MCP_CONNECT_ATTEMPTS
            )
            if not can_retry:
                raise
            delay = _MCP_CONNECT_RETRY_BASE_SEC * (2**attempt)
            print(
                "OpenHands MCP connection failed before the first turn "
                f"({attempt + 1}/{_MCP_CONNECT_ATTEMPTS}); retrying in {delay:.0f}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)


def byte_budget_condenser(llm):
    """Use the SDK's normal summarization before image history fills HTTP bodies.

    Tokens undercount base64 screenshots. Count the persisted event bytes as a
    conservative envelope (including tool definitions), and request the SDK's
    atomic-unit-preserving half-history condensation before reaching 16 MiB.
    The original conversation evidence is retained by the SDK.
    """
    from openhands.sdk.context.condenser.llm_summarizing_condenser import (
        LLMSummarizingCondenser,
        Reason,
    )

    class ByteBudgetCondenser(LLMSummarizingCondenser):
        def get_condensation_reasons(self, view, agent_llm=None):
            reasons = super().get_condensation_reasons(view, agent_llm)
            size = sum(
                len(event.model_dump_json(exclude_none=True).encode())
                for event in view.events
            )
            if size >= 8 * 1024 * 1024:
                reasons.add(Reason.REQUEST)
            return reasons

    return ByteBudgetCondenser(llm=llm, max_size=240)


def conversation_failure(error: BaseException) -> dict:
    """Preserve the SDK's typed cause across the native process boundary."""
    from openai import APIError
    from openhands.sdk.conversation.exceptions import ConversationRunError
    from openhands.sdk.llm.exceptions import (
        LLMAuthenticationError,
        LLMBadRequestError,
        LLMContextWindowExceedError,
        LLMMalformedConversationHistoryError,
        LLMNoResponseError,
        LLMRateLimitError,
        LLMServiceUnavailableError,
        LLMTimeoutError,
    )

    cause = error
    while isinstance(cause, ConversationRunError):
        cause = cause.original_exception
    model_api_error = isinstance(
        cause,
        (
            APIError,
            LLMAuthenticationError,
            LLMBadRequestError,
            LLMContextWindowExceedError,
            LLMMalformedConversationHistoryError,
            LLMNoResponseError,
            LLMRateLimitError,
            LLMServiceUnavailableError,
            LLMTimeoutError,
        ),
    )
    return {
        "message": str(error),
        "cause": {
            "kind": "model_api" if model_api_error else "sdk_runtime",
            "type": f"{type(cause).__module__}.{type(cause).__qualname__}",
            "message": str(cause),
        },
    }


class Client:
    def __init__(self):
        self.conversation = None
        self.lock = threading.RLock()
        self.worker = None
        self.running = False
        self.run_inputs = []
        self.failed = False
        self.closing = False
        self.inputs = {}
        # SDK steps hold the conversation state lock. Input admission holds
        # self.lock while send_message waits for that state lock, so a tool
        # running inside the step must never need self.lock in return.
        self.question_lock = threading.Lock()
        self.pending_questions = {}

    def event(self, event):
        value = event.model_dump(mode="json")
        if value.get("kind") == "MessageEvent" and value.get("source") == "user":
            sender = value.get("sender")
            if sender:
                self.inputs[sender] = value["id"]
        emit({"method": "event", "params": {"event": value}})

    def question_tools(self):
        """Load stable native types before restoring persisted SDK events."""
        name = "harbor_openhands_questions"
        module = sys.modules.get(name)
        if module is None:
            path = _CLIENT_ROOT / "openhands_question_tool.py"
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                raise RuntimeError("OpenHands native question tool is not installed")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return module.bind(self, emit)

    def initialize(self, params):
        verify_terminal_correction()
        verify_model_correction()

        from pydantic import SecretStr
        from openhands.sdk import Agent, AgentContext, Conversation, LLM, Tool
        from openhands.sdk.context import Skill
        from openhands.sdk.conversation import LocalConversation
        from openhands.tools.file_editor import FileEditorTool
        from openhands.tools.task_tracker import TaskTrackerTool
        from openhands.tools.terminal import TerminalTool

        if self.conversation is not None:
            raise RuntimeError("native SDK conversation is already initialized")
        options = params["options"]
        llm = LLM(
            model="openai/" + params["model"],
            base_url=os.environ["DESKTOP_MODEL_BASE_URL"]
            .rstrip("/")
            .removesuffix("/v1")
            + "/v1",
            api_key=SecretStr(os.environ["DESKTOP_MODEL_API_KEY"]),
            usage_id="assistant",
            capability_overrides=params.get("model_capabilities", {}),
            reasoning_effort=options["reasoning_effort"],
            **(
                {"temperature": options["temperature"]}
                if options["temperature"] is not None
                else {}
            ),
            **(
                {"litellm_extra_body": {"return_token_ids": True}}
                if options["collect_token_ids"]
                else {}
            ),
        )
        skills = {}
        if options["load_skills"]:
            for root in options["skill_paths"]:
                for path in sorted(Path(root).expanduser().glob("*/SKILL.md")):
                    skills.setdefault(
                        path.parent.name,
                        Skill(
                            name=path.parent.name,
                            content=path.read_text(),
                            source=str(path),
                            trigger=None,
                        ),
                    )
        mcp = build_mcp_config(params["mcp_servers"])
        agent = Agent(
            llm=llm,
            condenser=byte_budget_condenser(llm),
            tools=[
                Tool(name=TerminalTool.name),
                Tool(name=FileEditorTool.name),
                Tool(name=TaskTrackerTool.name),
                *(self.question_tools() if params.get("native_question") else []),
            ],
            agent_context=AgentContext(
                skills=list(skills.values()),
                system_message_suffix=params.get("system_instructions"),
            ),
            mcp_config=mcp,
        )
        persistence = params["config_directory"] + "/conversations"
        persisted = (
            Path(
                LocalConversation.get_persistence_dir(
                    persistence, UUID(params["session_id"])
                )
            )
            / "base_state.json"
        )
        if (
            type(params["resume"]) is not bool
            or type(params["persistent_workspace"]) is not bool
        ):
            raise ValueError("native SDK resume policy must be explicit")
        if params["resume"] != persisted.is_file():
            raise ValueError(
                "native conversation persistence does not match create/resume intent"
            )
        candidate = Conversation(
            agent=agent,
            workspace=params["cwd"],
            callbacks=[self.event],
            visualizer=None,
            persistence_dir=persistence,
            conversation_id=UUID(params["session_id"]),
            delete_on_close=not params["persistent_workspace"],
            **(
                {"max_iteration_per_run": options["max_iterations"]}
                if options["max_iterations"] is not None
                else {}
            ),
        )
        if not isinstance(candidate, LocalConversation):
            raise TypeError(
                "the native desktop profile requires a local SDK conversation"
            )
        self.conversation = candidate
        return {"session_id": str(self.conversation.id)}

    def submit(self, params):
        """Admit every input through one owner, regardless of its source.

        The SDK accepts messages during a run. A phase-delivery reply and an
        asynchronous user answer can therefore join the same worker; neither
        caller owns the right to start a second run. The worker seals its input
        set and completion under the same lock used for admission.
        """
        from openhands.sdk.conversation.response_utils import get_agent_final_response

        with self.lock:
            conversation = self.conversation
            if conversation is None or self.failed or self.closing:
                raise RuntimeError("native SDK conversation is unavailable for input")
            if params["sender"] in self.inputs:
                raise RuntimeError("native SDK input identity was submitted twice")
            send_message_with_mcp_retry(conversation, params["text"], params["sender"])
            input_id = self.inputs[params["sender"]]
            self.run_inputs.append(input_id)
            if self.running:
                return {"input_id": input_id}
            self.running = True

            def run():
                try:
                    while True:
                        conversation.run()
                        with self.lock:
                            status = conversation.state.execution_status.value
                            # send_message resets FINISHED to IDLE. An input
                            # admitted after run() returned, but before this
                            # lock was acquired, still belongs to this worker.
                            if status == "idle" and not self.closing:
                                continue
                            message = get_agent_final_response(
                                conversation.state.events
                            )
                            input_ids, self.run_inputs = self.run_inputs, []
                            self.running = False
                            emit(
                                {
                                    "method": "conversation/completed",
                                    "params": {
                                        "input_id": input_ids[0],
                                        "input_ids": input_ids,
                                        "status": status,
                                        "message": message,
                                    },
                                }
                            )
                            return
                except BaseException as error:
                    with self.lock:
                        self.running = False
                        self.failed = True
                        emit(
                            {
                                "method": "conversation/failed",
                                "params": conversation_failure(error),
                            }
                        )

            self.worker = threading.Thread(target=run, daemon=True)
            self.worker.start()
            return {"input_id": input_id}

    def close(self):
        with self.lock:
            self.closing = True
        with self.question_lock:
            for response in self.pending_questions.values():
                if response.empty():
                    response.put_nowait({"error": "native session is closing"})
        if self.conversation is not None:
            self.conversation.pause()
        if self.worker is not None:
            self.worker.join(timeout=20)
        if self.conversation is not None:
            self.conversation.close()


def main():
    sys.stdout = sys.stderr
    client = Client()
    handlers = {
        "initialize": client.initialize,
        "user": client.submit,
    }
    try:
        for raw in sys.stdin:
            request = json.loads(raw)
            if "method" not in request:
                with client.question_lock:
                    response = client.pending_questions.get(request.get("id"))
                    if response is not None:
                        response.put_nowait(request)
                        continue
            try:
                handler = handlers[request["method"]]
                emit({"id": request["id"], "result": handler(request["params"])})
            except Exception as error:
                emit(
                    {
                        "id": request["id"],
                        "error": {"code": -32000, "message": str(error)},
                    }
                )
    finally:
        client.close()


if __name__ == "__main__":
    main()
