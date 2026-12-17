"""Importable native tool types survive OpenHands conversation deserialization."""

from __future__ import annotations

import json
import queue
from uuid import uuid4

from openhands.sdk import Tool
from openhands.sdk.tool import (
    Action,
    Observation,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator


# Match answer_native_questions' object choices in the published schema.
# SDK validation returns malformed calls to the agent before user I/O.
class QuestionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, pattern=r"\S")
    description: str = ""


class UserQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: str = Field(min_length=1, pattern=r"\S")
    header: str = ""
    options: list[QuestionChoice] = Field(
        default_factory=list,
        description="Choices with a label and optional description; omit for free text.",
    )
    multiSelect: bool = False


class QuestionAction(Action):
    questions: list[UserQuestion] = Field(
        min_length=1,
        description="One or more questions with distinct nonempty question text.",
    )

    @field_validator("questions")
    @classmethod
    def unique_questions(cls, questions):
        if len({row.question for row in questions}) != len(questions):
            raise ValueError("questions must have unique text")
        return questions


class QuestionObservation(Observation):
    pass


class QuestionExecutor(ToolExecutor):
    def __init__(self, client, emit):
        self.client, self.emit = client, emit

    # v3.6 I-21: kept equal to harbor_cua.user_interaction.NO_RESPONSE_TEXT
    # (the pinned Claude Code's own "unanswered" result); this file runs inside
    # the guest from its source and cannot import the controller package.
    NO_RESPONSE_TEXT = "The user did not answer the questions."

    @classmethod
    def _result(cls, questions, answered):
        answers = answered.get("answers") or {}
        return {
            "questions": questions,
            "answers": {
                row["question"]: answers.get(row["question"], cls.NO_RESPONSE_TEXT)
                for row in questions
            },
        }

    def __call__(self, action, conversation=None):
        identity = str(uuid4())
        response = queue.Queue(maxsize=1)
        questions = [row.model_dump(mode="json") for row in action.questions]
        with self.client.question_lock:
            self.client.pending_questions[identity] = response
        try:
            self.emit(
                {
                    "id": identity,
                    "method": "question",
                    "params": {
                        "session_id": str(self.client.conversation.id),
                        "item_id": identity,
                        "questions": questions,
                    },
                }
            )
            # The controller answers once the user replied or the fixed
            # window passed; a native question waits, like a person asking.
            reply = response.get()
        finally:
            with self.client.question_lock:
                self.client.pending_questions.pop(identity, None)
        if "error" in reply:
            raise RuntimeError("the user could not be asked: " + str(reply["error"]))
        return QuestionObservation.from_text(
            json.dumps(self._result(questions, reply.get("result") or {}), ensure_ascii=False)
        )


class NativeQuestionTool(ToolDefinition):
    name = "AskUserQuestion"

    @classmethod
    def create(cls, *, client, emit, **_params):
        return [
            cls(
                action_type=QuestionAction,
                observation_type=QuestionObservation,
                description="Ask the user for information, a decision, or a personal action; continue from their reply.",
                executor=QuestionExecutor(client, emit),
            )
        ]


def bind(client, emit):
    # The executor belongs to this process's live native connection. Saved
    # events refer to stable top-level schemas, never a closure-local class.
    for definition in NativeQuestionTool.create(client=client, emit=emit):
        register_tool(NativeQuestionTool.name, definition)
    return [Tool(name=NativeQuestionTool.name)]
