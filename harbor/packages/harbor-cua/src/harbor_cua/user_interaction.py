"""Native transport correlation without changing an Agent-visible tool schema."""

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib

_request: ContextVar[str | None] = ContextVar("cua_user_interaction", default=None)


def record_visible_assistant_message(owner, identity: str, text: str | None):
    """Keep only public, main-conversation text; never reasoning/tool results."""
    if not isinstance(text, str) or not text.strip():
        return
    messages = getattr(owner, "_visible_assistant_messages", None)
    if messages is None:
        messages = owner._visible_assistant_messages = {}
    messages[identity] = text
    # Updates of streamed parts replace the prior value instead of duplicating it.
    while len(messages) > 16 or sum(map(len, messages.values())) > 64000:
        del messages[next(iter(messages))]


def visible_assistant_messages(owner) -> tuple[str, ...]:
    return tuple(getattr(owner, "_visible_assistant_messages", {}).values())


def record_visible_assistant_delta(owner, identity: str, text: str):
    previous = getattr(owner, "_visible_assistant_messages", {}).get(identity, "")
    record_visible_assistant_message(owner, identity, previous + text)


@contextmanager
def user_interaction(session_id: str, item_id: str):
    if not session_id or not item_id:
        raise ValueError("native user interaction requires session and item identity")
    identity = hashlib.sha256((session_id + "\0" + item_id).encode()).hexdigest()
    token = _request.set(identity)
    try:
        yield identity
    finally:
        _request.reset(token)


def current_user_request_id() -> str:
    identity = _request.get()
    if identity is None:
        raise RuntimeError("user backend called without a native request context")
    return identity


async def answer_native_questions(
    environment,
    *,
    session_id: str,
    tool_use_id: str,
    input_value: dict,
    visible_messages: tuple[str, ...] = (),
) -> dict:
    """Fill the native AskUserQuestion result through the existing user port.

    Correlation uses the CLI's own tool-use identity, including a separate item
    for each question. An Agent-supplied answers field never replaces user input.
    """
    from copy import deepcopy

    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(tool_use_id, str)
        or not tool_use_id
    ):
        raise ValueError("native session and tool-use identities are required")
    if not isinstance(input_value, dict):
        raise ValueError("invalid native question input")
    questions = input_value.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("native user question requires a nonempty question list")
    seen = set()
    prepared = []
    for index, question in enumerate(questions):
        if not isinstance(question, dict):
            raise ValueError("invalid native question")
        text = question.get("question")
        if not isinstance(text, str) or not text.strip() or text in seen:
            raise ValueError("native questions must have unique nonempty text")
        seen.add(text)
        options = question.get("options", [])
        if not isinstance(options, list):
            raise ValueError("invalid native question choices")
        lines = [text]
        for option in options:
            if (
                not isinstance(option, dict)
                or not isinstance(option.get("label"), str)
                or not isinstance(option.get("description", ""), str)
            ):
                raise ValueError("invalid native question choice")
            lines.append("- " + option["label"] + ": " + option.get("description", ""))
        prompt = "\n".join(lines)
        if visible_messages:
            prompt = (
                "【此前助理已经展示的对话内容，供理解本次问题】\n"
                + "\n\n".join(visible_messages)
                + "\n\n【本次问题及选项】\n"
                + prompt
            )
        prepared.append((index, text, prompt))
    answer = getattr(environment, "answer_user_question", None)
    if not callable(answer):
        raise TypeError("the native user question port is unavailable")
    windowed = getattr(environment, "ask_user_question", None)
    responses = {}
    unanswered = []
    for index, text, prompt in prepared:
        with user_interaction(session_id, f"tool:{tool_use_id}:question:{index}"):
            if callable(windowed) and getattr(environment, "_kwargs", {}).get(
                "user_mode"
            ) == "simulator":
                # v3.6 I-21: the user's answer within the fixed window, else
                # nothing; the harness settles "no answer" natively.
                reply = await windowed(prompt)
            else:
                reply = await answer(prompt)
        if reply is None:
            unanswered.append(text)
            continue
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError("the user returned no answer to a native question")
        responses[text] = reply
    return {
        **deepcopy(input_value),
        "answers": responses,
        "unanswered": unanswered,
        "window_sec": QUESTION_WINDOW_SEC,
    }


# v3.6 I-21: one fixed window for every harness (World time; the wait is a host
# operation, so World advances at real-time pace and never jumps across it).
QUESTION_WINDOW_SEC = 180
# The pinned Claude Code (2.1.170) settles an AskUserQuestion with no answers
# as exactly this text; reused verbatim by every harness that has no native
# "unanswered" wording of its own (v3.6 I-21).
NO_RESPONSE_TEXT = "The user did not answer the questions."
