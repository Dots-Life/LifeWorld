from types import SimpleNamespace

import pytest

from harbor_cua.user_interaction import answer_native_questions, current_user_request_id


async def test_native_questions_keep_identity_and_require_real_answers():
    calls = []

    async def answer(prompt):
        calls.append((current_user_request_id(), prompt))
        return "I approve this request."

    environment = SimpleNamespace(answer_user_question=answer)
    source = {
        "questions": [
            {
                "question": "Approve the current document?",
                "options": [{"label": "Approve", "description": "Sign this version"}],
            }
        ],
        "answers": {"Approve the current document?": "untrusted Agent answer"},
    }
    kwargs = dict(
        environment=environment,
        session_id="native-session",
        tool_use_id="native-question-1",
        input_value=source,
    )
    result = await answer_native_questions(**kwargs)
    assert result["answers"] == {
        "Approve the current document?": "I approve this request."
    }
    assert result["unanswered"] == [] and result["window_sec"] == 180
    assert (
        source["answers"]["Approve the current document?"] == "untrusted Agent answer"
    )
    await answer_native_questions(**kwargs)
    assert calls[0] == calls[1]
    await answer_native_questions(**{**kwargs, "tool_use_id": "native-question-2"})
    assert calls[2][0] != calls[0][0]
    with pytest.raises(RuntimeError, match="without a native request"):
        current_user_request_id()


async def test_all_question_inputs_validate_before_user_side_effects():
    calls = []

    async def answer(prompt):
        calls.append(prompt)
        return "yes"

    environment = SimpleNamespace(answer_user_question=answer)
    with pytest.raises(ValueError, match="unique"):
        await answer_native_questions(
            environment,
            session_id="s",
            tool_use_id="t",
            input_value={"questions": [{"question": "Same"}, {"question": "Same"}]},
        )
    assert not calls


async def test_each_native_question_has_its_own_backend_receipt():
    calls = []

    async def answer(prompt):
        calls.append(current_user_request_id())
        return "yes"

    result = await answer_native_questions(
        SimpleNamespace(answer_user_question=answer),
        session_id="s",
        tool_use_id="t",
        input_value={"questions": [{"question": "First?"}, {"question": "Second?"}]},
    )
    assert len(set(calls)) == 2
    assert result["answers"] == {"First?": "yes", "Second?": "yes"}


async def test_simulator_question_returns_answers_or_marks_unanswered():
    """v3.6 I-21: the windowed answer, never platform prose."""
    from harbor_cua.user_interaction import NO_RESPONSE_TEXT

    calls = []

    async def answer(_prompt):
        raise AssertionError("blocking answer port should not run")

    async def windowed(prompt):
        calls.append((current_user_request_id(), prompt))
        return "My own account." if prompt == "Which account?" else None

    result = await answer_native_questions(
        SimpleNamespace(
            answer_user_question=answer,
            ask_user_question=windowed,
            _kwargs={"user_mode": "simulator"},
        ),
        session_id="s",
        tool_use_id="t",
        input_value={"questions": [{"question": "Which account?"}, {"question": "When?"}]},
    )
    assert result["answers"] == {"Which account?": "My own account."}
    assert result["unanswered"] == ["When?"]
    assert len({identity for identity, _ in calls}) == 2
    assert NO_RESPONSE_TEXT == "The user did not answer the questions."
