from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor_cua.user_interaction import (
    answer_native_questions,
    record_visible_assistant_message,
    visible_assistant_messages,
)


@pytest.mark.asyncio
async def test_confirmation_includes_already_visible_checklist_without_changing_native_question():
    session = SimpleNamespace()
    record_visible_assistant_message(
        session, "checklist", "申请编号 A1；职位类别在职人员；单位地址12层。"
    )
    environment = SimpleNamespace(
        answer_user_question=AsyncMock(return_value="确认无误")
    )
    question = {
        "question": "请确认以上内容。",
        "options": [{"label": "确认", "description": "核对后生成"}],
    }
    result = await answer_native_questions(
        environment,
        session_id="native-main",
        tool_use_id="native-question",
        input_value={"questions": [question]},
        visible_messages=visible_assistant_messages(session),
    )
    delivered = environment.answer_user_question.await_args.args[0]
    assert "申请编号 A1" in delivered and "单位地址12层" in delivered
    assert delivered.index("申请编号 A1") < delivered.index("【本次问题及选项】")
    assert result["questions"] == [question]
    assert result["answers"] == {"请确认以上内容。": "确认无误"}


def test_streamed_public_message_is_replaced_and_other_sessions_are_isolated():
    first, second = SimpleNamespace(), SimpleNamespace()
    record_visible_assistant_message(first, "same-part", "单位地址")
    record_visible_assistant_message(first, "same-part", "单位地址为12层")
    assert visible_assistant_messages(first) == ("单位地址为12层",)
    assert visible_assistant_messages(second) == ()


@pytest.mark.asyncio
async def test_codex_only_retains_public_main_thread_text():
    from harbor_cua.codex_server import CodexAppServerSession

    session = CodexAppServerSession(
        None, environment=None, model="model", provider="provider", cwd="/home/user"
    )
    session.session_id = "main"
    session.owned_threads = {"main", "child"}
    for thread in ["main", "child"]:
        for delta in ["公开", "流式清单"]:
            await session._notification(
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": thread,
                        "itemId": "stream",
                        "delta": delta,
                    },
                },
                AsyncMock(),
            )
    for thread, kind, text in [
        ("main", "reasoning", "PRIVATE_REASONING"),
        ("child", "agentMessage", "CHILD_PRIVATE"),
        ("main", "agentMessage", "公开清单"),
    ]:
        await session._notification(
            {
                "method": "item/completed",
                "params": {
                    "threadId": thread,
                    "turnId": "turn",
                    "item": {
                        "id": kind + thread,
                        "type": kind,
                        "text": text,
                        "phase": "commentary",
                    },
                },
            },
            AsyncMock(),
        )
    assert visible_assistant_messages(session) == ("公开流式清单", "公开清单")


@pytest.mark.asyncio
async def test_openhands_does_not_treat_tool_results_or_reasoning_as_public_messages():
    from harbor_cua.openhands import OpenHandsConversationSession

    session = OpenHandsConversationSession(None, environment=None, parameters={})
    for kind in ["ObservationEvent", "MessageEvent"]:
        await session._notification(
            {
                "method": "event",
                "params": {
                    "event": {
                        "kind": kind,
                        "source": "agent",
                        "id": kind,
                        "llm_message": {
                            "role": "assistant",
                            "content": [
                                {"type": "thinking", "text": "PRIVATE"},
                                {"type": "text", "text": "公开表单"},
                            ],
                        },
                    }
                },
            },
            AsyncMock(),
        )
    assert visible_assistant_messages(session) == ("公开表单",)
