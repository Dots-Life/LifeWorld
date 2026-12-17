from threading import RLock
from types import SimpleNamespace

import pytest

pytest.importorskip("openhands.sdk")

from harbor_cua.openhands_question_tool import QuestionExecutor


class Client:
    def __init__(self):
        self.question_lock = RLock()
        self.pending_questions = {}
        self.conversation = SimpleNamespace(id="conversation")


def _action(question):
    return SimpleNamespace(
        questions=[
            SimpleNamespace(
                question=question,
                model_dump=lambda mode: {
                    "question": question,
                    "header": "",
                    "options": [],
                    "multiSelect": False,
                },
            )
        ]
    )


def test_question_tool_waits_and_returns_answer_or_away_text():
    """v3.6 I-21: the tool waits for the controller's windowed answer."""
    for answers, expected in (
        ({"Which account?": "My own."}, "My own."),
        ({}, "The user did not answer the questions."),
    ):
        client = Client()
        emitted = []

        def emit(row, client=client, answers=answers):
            emitted.append(row)
            client.pending_questions[row["id"]].put_nowait(
                {"id": row["id"], "result": {"answers": answers}}
            )

        observation = QuestionExecutor(client, emit)(_action("Which account?"))
        assert expected in observation.text
        assert "has not replied yet" not in observation.text
        assert emitted[0]["method"] == "question"
        assert client.pending_questions == {}
