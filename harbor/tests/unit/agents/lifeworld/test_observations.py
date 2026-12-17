import json

import pytest

from harbor.agents.lifeworld.events import (
    EVENTS_FILENAME,
    ClaudeObservationReader,
    ObservationWriter,
    claude_observations,
)
from harbor.agents.lifeworld.codecs import NativeObservationReader
from harbor.environments.lifeworld.terminal_recording import (
    load_observation_terminal_mutations,
)
from harbor.models.trial.outcome import EvaluatorFaultError, EvidenceFaultError

AT = "2026-09-18T10:00:00+00:00"


def append_raw(root, name, rows):
    with (root / name).open("a") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def test_codex_queue_and_actor_same_text_keep_distinct_input_origins(tmp_path):
    from harbor.agents.lifeworld.trajectory import write_trajectory

    text = "请继续检查材料进度。"
    # The genuine delivery is journaled before its native echo, including while
    # its acceptance receipt is still being processed independently.
    append_raw(
        tmp_path,
        "native-user-delivery.jsonl",
        [{"status": "submitting", "submitted_message_id": "actor-id"}],
    )
    rows = [
        {
            "method": "item/completed",
            "params": {
                "threadId": "main",
                "turnId": identity + "-turn",
                "item": {
                    "type": "userMessage",
                    "id": identity + "-item",
                    "clientId": identity,
                    "content": [{"type": "text", "text": text}],
                },
            },
        }
        for identity in ("actor-id", "queue-id")
    ]
    append_raw(tmp_path, "native-events.jsonl", rows)
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": i,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": f"source-{i}",
            }
            for i in (1, 2)
        ],
    )
    reader = NativeObservationReader(tmp_path, "codex")
    reader.sync(final=True)
    observations = [
        json.loads(line) for line in reader.writer.path.read_text().splitlines()
    ]
    assert [row["data"] for row in observations] == [
        {"text": text},
        {"text": text, "origin": "native_session"},
    ]
    write_trajectory(tmp_path, harness="codex", version="fixture", model="fixture")
    steps = json.loads((tmp_path / "trajectory.json").read_text())["steps"]
    assert [step["extra"]["message_origin"] for step in steps] == [
        "user",
        "native_session",
    ]
    # Observing queue input never fabricates another delivery/interaction ACK.
    assert len((tmp_path / "native-user-delivery.jsonl").read_text().splitlines()) == 1


def test_codex_question_response_requires_matching_native_call_and_queue_receipt(
    tmp_path,
):
    from datetime import datetime
    from harbor.agents.lifeworld.trajectory import write_trajectory

    reader = NativeObservationReader(tmp_path, "codex")
    call = {
        "id": 0,
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "ask-1",
            "questions": [{"id": "date", "question": "Which date?"}],
        },
    }
    answer = {
        "request": call,
        "response": {"id": 0, "result": {"answers": {"date": {"answers": ["Friday"]}}}},
        "delivery": "input_queued",
        "world_time_ns": int(datetime.fromisoformat(AT).timestamp()) * 10**9,
        "host_observed_at": AT,
    }
    append_raw(tmp_path, "native-question-responses.jsonl", [answer])
    reader.sync()
    assert not reader.writer.path.exists()
    append_raw(tmp_path, "native-events.jsonl", [call])
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": 1,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "native-call",
            }
        ],
    )
    reader.sync(final=True)
    reader.sync(final=True)
    write_trajectory(tmp_path, harness="codex", version="fixture", model="fixture")
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    step = trajectory["steps"][0]
    assert "Friday" in step["observation"]["results"][0]["content"]
    assert len(step["observation"]["results"]) == 1
    assert step["extra"]["tool_result_time_basis"] == "world"
    append_raw(
        tmp_path,
        "native-question-responses.jsonl",
        [{**answer, "response": {"id": 99, "result": {}}}],
    )
    with pytest.raises(EvidenceFaultError, match="response evidence"):
        reader.sync(final=True)


@pytest.mark.parametrize("journal_exists", [False, True])
def test_codex_final_questions_require_a_response_receipt(tmp_path, journal_exists):
    call = {
        "id": 0,
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "ask-1",
            "questions": [{"id": "date", "question": "Which date?"}],
        },
    }
    append_raw(tmp_path, "native-events.jsonl", [call])
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": 1,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "native-call",
            }
        ],
    )
    if journal_exists:
        (tmp_path / "native-question-responses.jsonl").touch()
    reader = NativeObservationReader(tmp_path, "codex")
    reader.sync()  # A live question genuinely remains pending.
    with pytest.raises(EvidenceFaultError, match="without response receipts"):
        reader.sync(final=True)


@pytest.mark.parametrize("thread_id", ["thread-1", "unrelated-thread"])
@pytest.mark.parametrize("resolved_before_interruption", [False, True])
def test_codex_native_interruption_does_not_invent_a_question_result(
    tmp_path, thread_id, resolved_before_interruption
):
    rows = [
        {
            "id": 0,
            "method": "item/tool/requestUserInput",
            "params": {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "ask-1",
                "questions": [{"id": "date", "question": "Which date?"}],
            },
        },
        {
            "method": "turn/completed",
            "params": {
                "threadId": thread_id,
                "turn": {"id": "turn-1", "status": "interrupted"},
            },
        },
    ]
    rows.insert(
        1 if resolved_before_interruption else 2,
        {
            "method": "serverRequest/resolved",
            "params": {"threadId": "thread-1", "requestId": 0},
        },
    )
    append_raw(tmp_path, "native-events.jsonl", rows)
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": index,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "native-event-" + str(index),
            }
            for index in range(1, len(rows) + 1)
        ],
    )
    reader = NativeObservationReader(tmp_path, "codex")
    if thread_id != "thread-1" or resolved_before_interruption:
        with pytest.raises(EvidenceFaultError, match="without response receipts"):
            reader.sync(final=True)
    else:
        reader.sync(final=True)
        events = [
            json.loads(line) for line in reader.writer.path.read_text().splitlines()
        ]
        assert [event["kind"] for event in events] == ["tool_call"]


def test_codex_child_threads_keep_same_named_questions_and_answers_separate(tmp_path):
    from datetime import datetime

    rows = []
    answers = []
    for thread, reply in [("parent-thread", "Friday"), ("child-thread", "Monday")]:
        call = {
            "id": 0,
            "method": "item/tool/requestUserInput",
            "params": {
                "threadId": thread,
                "turnId": "turn-1",
                "itemId": "ask-1",
                "questions": [{"id": "date", "question": "Which date?"}],
            },
        }
        rows.append(call)
        answers.append(
            {
                "request": call,
                "response": {
                    "id": 0,
                    "result": {"answers": {"date": {"answers": [reply]}}},
                },
                "delivery": "input_queued",
                "world_time_ns": int(datetime.fromisoformat(AT).timestamp()) * 10**9,
                "host_observed_at": AT,
            }
        )
    append_raw(tmp_path, "native-events.jsonl", rows)
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": index,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "native-event-" + str(index),
            }
            for index in range(1, len(rows) + 1)
        ],
    )
    append_raw(tmp_path, "native-question-responses.jsonl", answers[:1])
    reader = NativeObservationReader(tmp_path, "codex")
    with pytest.raises(EvidenceFaultError, match="without response receipts"):
        reader.sync(final=True)
    append_raw(tmp_path, "native-question-responses.jsonl", answers[1:])
    reader.sync(final=True)
    events = [json.loads(line) for line in reader.writer.path.read_text().splitlines()]
    calls = [
        event["data"]["call_id"] for event in events if event["kind"] == "tool_call"
    ]
    replies = [event["data"] for event in events if event["kind"] == "tool_result"]
    assert len(set(calls)) == 2
    assert {reply["call_id"] for reply in replies} == set(calls)
    assert replies[0]["output"]["answers"]["date"]["answers"] == ["Friday"]
    assert replies[1]["output"]["answers"]["date"]["answers"] == ["Monday"]
    (tmp_path / "native-question-responses.jsonl").unlink()
    with pytest.raises(EvidenceFaultError, match="journal disappeared"):
        reader.sync(final=True)


def test_writer_replays_identical_event_but_rejects_conflict_and_post_final(tmp_path):
    writer = ObservationWriter(tmp_path, harness="codex")
    event = dict(
        event_id="message-1",
        kind="assistant_message",
        data={"text": "hello"},
        observed_at=AT,
    )
    writer.append(**event)
    ObservationWriter(tmp_path, harness="codex").append(**event)
    assert len((tmp_path / EVENTS_FILENAME).read_text().splitlines()) == 1
    with pytest.raises(ValueError, match="conflicts"):
        writer.append(**{**event, "data": {"text": "changed"}})
    writer.append(
        event_id="done",
        kind="run_complete",
        data={"message": "Finished"},
        observed_at=AT,
    )
    with pytest.raises(ValueError, match="follows terminal"):
        writer.append(**{**event, "event_id": "late"})


def test_writer_io_failure_is_sticky_and_never_acknowledged(tmp_path, monkeypatch):
    writer = ObservationWriter(tmp_path, harness="codex")
    monkeypatch.setattr(
        "harbor.utils.snapshots.os.fsync",
        lambda fd: (_ for _ in ()).throw(OSError("disk error")),
    )
    event = dict(
        event_id="one", kind="assistant_message", data={"text": "hi"}, observed_at=AT
    )
    with pytest.raises(OSError, match="disk error"):
        writer.append(**event)
    assert "one" not in writer._seen
    with pytest.raises(OSError, match="previously failed"):
        writer.append(**event)


def test_claude_reader_waits_for_complete_line_and_controller_receipt(tmp_path):
    reader = ClaudeObservationReader(tmp_path)
    row = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "thinking", "thinking": "private reasoning"},
                {"type": "text", "text": "Visible result"},
            ]
        },
    }
    raw = json.dumps(row) + "\n"
    path = tmp_path / "claude-code.events.jsonl"
    path.write_text(raw[:-1])
    reader.sync()
    path.write_text(raw)
    reader.sync()
    assert not reader.writer.path.exists()
    append_raw(
        tmp_path,
        "claude-code.events.timing.jsonl",
        [
            {
                "line": 1,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "fixture-source",
            }
        ],
    )
    reader.sync()
    reader.sync()
    rows = [json.loads(line) for line in reader.writer.path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["data"] == {"text": "Visible result"}
    assert rows[0]["observed_at"] == AT
    assert "private reasoning" not in reader.writer.path.read_text()


def test_failed_claude_native_result_never_fabricates_completion():
    assert (
        claude_observations(
            {"type": "result", "subtype": "error", "is_error": True, "result": "oops"}
        )
        == []
    )


@pytest.mark.parametrize("stdout", ["", "partial output\n"])
@pytest.mark.parametrize("content_blocks", [False, True])
def test_claude_background_result_retains_native_status(stdout, content_blocks):
    text = (
        "Command running in background with ID: background-1. "
        "Output is being written to: /tmp/tasks/background-1.output."
    )
    content = [{"type": "text", "text": text}] if content_blocks else text
    row = {
        "type": "user",
        "tool_use_result": {
            "stdout": stdout,
            "stderr": "",
            "backgroundTaskId": "background-1",
            "interrupted": False,
        },
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "content": content,
                    "is_error": False,
                }
            ]
        },
    }
    original = json.dumps(row)

    assert claude_observations(row) == [
        (
            "tool_result",
            {"call_id": "call-1", "output": content, "is_error": False},
        )
    ]
    assert json.dumps(row) == original


@pytest.mark.parametrize(
    ("content", "is_error", "interrupted"),
    [
        ("", False, False),
        ("Command interrupted by user", True, True),
        ("Command failed before producing output", True, False),
        ("No output expected", False, False),
    ],
)
def test_claude_empty_streams_do_not_erase_native_result(
    content, is_error, interrupted
):
    row = {
        "type": "user",
        "tool_use_result": {
            "stdout": "",
            "stderr": "",
            "interrupted": interrupted,
        },
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-1",
                    "content": content,
                    "is_error": is_error,
                }
            ]
        },
    }
    assert claude_observations(row) == [
        (
            "tool_result",
            {"call_id": "call-1", "output": content, "is_error": is_error},
        )
    ]


def test_claude_background_status_survives_reader_trajectory_and_terminal(tmp_path):
    from harbor.agents.lifeworld.trajectory import write_trajectory

    command = 'grep -rl "document" / 2>/dev/null | head -20'
    status = (
        "Command running in background with ID: by78wes1s. "
        "Output is being written to: /tmp/tasks/by78wes1s.output. "
        "You will be notified when it completes."
    )
    append_raw(
        tmp_path,
        "claude-code.events.jsonl",
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "bash-1",
                            "name": "Bash",
                            "input": {"command": command},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "bash-1",
                            "content": status,
                            "is_error": False,
                        }
                    ]
                },
                "tool_use_result": {
                    "stdout": "",
                    "stderr": "",
                    "interrupted": False,
                    "isImage": False,
                    "noOutputExpected": False,
                    "backgroundTaskId": "by78wes1s",
                    "assistantAutoBackgrounded": False,
                },
            },
        ],
    )
    host_at = "2026-10-24T04:42:28.929432+00:00"
    append_raw(
        tmp_path,
        "claude-code.events.timing.jsonl",
        [
            {
                "line": index,
                "world_time": AT,
                "host_observed_at": host_at,
                "source_id": f"native-background:{index}",
            }
            for index in (1, 2)
        ],
    )
    raw = (tmp_path / "claude-code.events.jsonl").read_bytes()
    reader = ClaudeObservationReader(tmp_path, complete_on_result=False)
    reader.sync(final=True)
    reader.sync(final=True)
    observations = [
        json.loads(line) for line in reader.writer.path.read_text().splitlines()
    ]
    assert [row["kind"] for row in observations] == ["tool_call", "tool_result"]
    result = observations[-1]
    assert result["external_event_id"] == "claude:native-background:2:2:0"
    assert result["observed_at"] == AT
    assert result["data"] == {
        "call_id": "bash-1",
        "output": status,
        "is_error": False,
    }

    write_trajectory(
        tmp_path, harness="claude-code", version="fixture", model="fixture"
    )
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert trajectory["extra"]["run_complete"] is False
    assert len(trajectory["steps"]) == 1
    step = trajectory["steps"][0]
    assert step["observation"]["results"] == [
        {"source_call_id": "bash-1", "content": status}
    ]
    assert step["extra"]["tool_result_at"] == AT
    assert step["extra"]["tool_result_host_observed_at"] == host_at
    assert step["extra"]["tool_result_is_error"] is False
    terminal = load_observation_terminal_mutations(reader.writer.path)
    assert [item.text for item in terminal] == [command, status]
    assert (tmp_path / "claude-code.events.jsonl").read_bytes() == raw


def test_claude_background_task_notice_is_labeled_apart_from_user_input(tmp_path):
    row = {
        "type": "user",
        "uuid": "internal-task-notice",
        "message": {
            "content": (
                "<task-notification>\n"
                "<task-id>bvumjgzli</task-id>\n"
                "<status>completed</status>\n"
                "<summary>Background command completed</summary>\n"
                "</task-notification>"
            )
        },
    }
    (tmp_path / "claude-code.events.jsonl").write_text(json.dumps(row) + "\n")
    append_raw(
        tmp_path,
        "claude-code.events.timing.jsonl",
        [
            {
                "line": 1,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "fixture-source",
            }
        ],
    )
    reader = ClaudeObservationReader(tmp_path, complete_on_result=False)
    reader.sync(final=True)
    rows = [json.loads(line) for line in reader.writer.path.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["kind"] == "user_message"
    assert rows[0]["data"]["origin"] == "background_process"


def test_claude_scheduled_task_notice_has_scheduled_origin(tmp_path):
    row = {
        "type": "user",
        "uuid": "scheduled-task-trigger",
        "origin": {"kind": "task-notification", "subkind": "scheduled-trigger"},
        "message": {
            "content": (
                "<task-notification>\n"
                "<task-id>cron-1</task-id>\n"
                "<status>completed</status>\n"
                "<summary>Check the visa result</summary>\n"
                "</task-notification>"
            )
        },
    }
    (tmp_path / "claude-code.events.jsonl").write_text(json.dumps(row) + "\n")
    append_raw(
        tmp_path,
        "claude-code.events.timing.jsonl",
        [
            {
                "line": 1,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "scheduled-source",
            }
        ],
    )
    reader = ClaudeObservationReader(tmp_path, complete_on_result=False)
    reader.sync(final=True)
    rows = [json.loads(line) for line in reader.writer.path.read_text().splitlines()]
    assert rows[0]["data"]["origin"] == "scheduled_task"


def test_claude_sdk_task_status_is_a_runtime_event_not_a_model_input(tmp_path):
    """Native R139 sequence: foreground Bash, SDK task status, tool result.

    Claude Code emits system/task_notification for every tracked task, but the
    model never receives it; only a background task's native `user` notice
    reaches the model. ATIF must not show the status as a user turn between a
    tool call and its result.
    """
    from harbor.agents.lifeworld.trajectory import write_trajectory

    call = "call_00_2dE8SOXfywHitgCxfPuk4765"
    rows = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": call,
                        "name": "Bash",
                        "input": {
                            "command": "sleep 3",
                            "description": "Wait for hotel site to load",
                        },
                    }
                ],
            },
        },
        {
            "type": "system",
            "subtype": "task_started",
            "task_id": "bpt5ho1vy",
            "tool_use_id": call,
            "description": "Wait for hotel site to load",
            "task_type": "local_bash",
        },
        {
            "type": "system",
            "subtype": "task_notification",
            "task_id": "bpt5ho1vy",
            "tool_use_id": call,
            "status": "completed",
            "output_file": "",
            "summary": "Wait for hotel site to load",
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "tool_use_id": call,
                        "type": "tool_result",
                        "content": "(Bash completed with no output)",
                        "is_error": False,
                    }
                ],
            },
        },
        # A real background completion notice: model-visible native user row.
        {
            "type": "user",
            "origin": {"kind": "task-notification"},
            "message": {
                "role": "user",
                "content": "<task-notification>\n<task-id>b48e5pdtg</task-id>\n"
                '<status>completed</status>\n<summary>Background command "Search" '
                "completed (exit code 0)</summary>\n</task-notification>",
            },
        },
    ]
    (tmp_path / "claude-code.events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    append_raw(
        tmp_path,
        "claude-code.events.timing.jsonl",
        [
            {"line": line, "world_time": AT, "host_observed_at": AT, "source_id": "s"}
            for line in range(1, len(rows) + 1)
        ],
    )
    reader = ClaudeObservationReader(tmp_path, complete_on_result=False)
    reader.sync(final=True)
    observed = [
        json.loads(line) for line in reader.writer.path.read_text().splitlines()
    ]
    kinds = [row["kind"] for row in observed]
    assert kinds == ["tool_call", "runtime_event", "tool_result", "user_message"]
    status = observed[1]["data"]
    assert status["event_type"] == "harness_task_notification"
    assert status["native"]["tool_use_id"] == call
    assert "<task-id>bpt5ho1vy</task-id>" in status["text"]
    assert observed[3]["data"]["origin"] == "background_process"

    write_trajectory(tmp_path, harness="claude-code", version="t", model="m")
    steps = json.loads((tmp_path / "trajectory.json").read_text())["steps"]
    user_steps = [step for step in steps if step["source"] == "user"]
    # Only the model-visible background notice is a user turn.
    assert len(user_steps) == 1 and "b48e5pdtg" in user_steps[0]["message"]
    tool_step = steps[0]
    assert tool_step["tool_calls"][0]["tool_call_id"] == call
    assert tool_step["observation"]["results"][0]["content"]
    assert tool_step["extra"]["runtime_events"][0]["native"]["task_id"] == "bpt5ho1vy"


def test_native_observations_drive_actor_atif_and_terminal_from_same_events(tmp_path):
    from harbor.agents.lifeworld.adapters import LifeWorldCodex

    events = [
        {
            "method": "item/started",
            "params": {
                "item": {
                    "type": "commandExecution",
                    "id": "c1",
                    "command": "printf done",
                    "cwd": "/home/user",
                }
            },
        },
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "commandExecution",
                    "id": "c1",
                    "aggregatedOutput": "done",
                    "exitCode": 0,
                    "status": "completed",
                }
            },
        },
        {
            "method": "item/completed",
            "params": {"item": {"type": "agentMessage", "text": "Done"}},
        },
        {
            "method": "turn/completed",
            "params": {"turn": {"id": "native-turn", "status": "completed"}},
        },
    ]
    append_raw(tmp_path, "native-events.jsonl", events)
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": n,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "fixture-source",
            }
            for n in range(1, 5)
        ],
    )
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")
    agent.sync_observations()
    # A native turn result is still not the end of the user conversation.
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert not trajectory["extra"]["run_complete"]
    agent._episode_completion = {
        "event_id": "episode",
        "kind": "run_complete",
        "data": {"message": "Done"},
        "observed_at": AT,
    }
    agent.finalize_observations()
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert trajectory["steps"][0]["observation"]["results"][0]["content"] == "done"
    assert trajectory["steps"][-1]["message"] == "Done"
    assert trajectory["extra"]["run_complete"]
    terminal = load_observation_terminal_mutations(agent._reader.writer.path)
    assert [item.text for item in terminal] == ["printf done", "done"]


def test_opencode_repeated_part_updates_do_not_repeat_actions(tmp_path):
    reader = NativeObservationReader(tmp_path, "opencode")
    part = {
        "type": "tool",
        "callID": "one",
        "tool": "bash",
        "state": {"status": "pending", "input": {}},
    }

    def project():
        return reader.project(
            {
                "method": "event",
                "params": {
                    "type": "message.part.updated",
                    "properties": {"part": part},
                },
            }
        )

    assert project() == []
    part["state"] = {"status": "running", "input": {"command": "pwd"}}
    assert project() == [
        (
            "tool_call",
            {"call_id": "one", "name": "shell", "arguments": {"command": "pwd"}},
        )
    ]
    assert project() == []
    part["state"] = {
        "status": "completed",
        "input": {"command": "pwd"},
        "output": "/home/user",
    }
    assert project()[0][0] == "tool_result"
    assert project() == []


@pytest.mark.parametrize("arguments", [{"command": "sleep 60"}, {}])
def test_opencode_start_uses_running_arguments_and_world_receipt(tmp_path, arguments):
    reader = NativeObservationReader(tmp_path, "opencode")
    states = [
        {"status": "pending", "input": {}},
        {"status": "running", "input": arguments},
        {"status": "completed", "input": arguments, "output": "done"},
    ]
    append_raw(
        tmp_path,
        "native-events.jsonl",
        [
            {
                "method": "event",
                "params": {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "type": "tool",
                            "callID": "one",
                            "tool": "bash",
                            "state": state,
                        }
                    },
                },
            }
            for state in states
        ],
    )
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": i,
                "world_time": f"2026-09-21T01:00:0{i}+00:00",
                "host_observed_at": f"2026-09-25T01:00:0{i}+00:00",
                "source_id": f"frame-{i}",
            }
            for i in (1, 2, 3)
        ],
    )
    reader.sync(final=True)
    observations = [
        json.loads(line) for line in reader.writer.path.read_text().splitlines()
    ]
    assert [row["kind"] for row in observations] == ["tool_call", "tool_result"]
    assert observations[0]["data"]["arguments"] == arguments
    assert observations[0]["observed_at"] == "2026-09-21T01:00:02+00:00"
    assert observations[0]["external_event_id"] == "opencode:frame-2:2:0"


@pytest.mark.parametrize("status", ["completed", "error"])
def test_opencode_pending_cannot_supply_a_missing_running_start(tmp_path, status):
    reader = NativeObservationReader(tmp_path, "opencode")
    part = {"type": "tool", "callID": "one", "tool": "bash"}

    def event(state):
        return {
            "type": "message.part.updated",
            "properties": {"part": {**part, "state": state}},
        }

    assert reader.opencode_event(event({"status": "pending", "input": {}})) == []
    with pytest.raises(EvaluatorFaultError, match="without its timestamped start"):
        reader.opencode_event(event({"status": status, "input": {"command": "pwd"}}))


@pytest.mark.parametrize("harness", ["codex", "opencode", "openhands-sdk"])
def test_native_empty_text_is_not_an_assistant_message(tmp_path, harness):
    reader = NativeObservationReader(tmp_path, harness)
    if harness == "codex":

        def event(text):
            return {
                "method": "item/completed",
                "params": {"item": {"type": "agentMessage", "text": text}},
            }
    elif harness == "opencode":
        reader.messages["message"] = "assistant"

        def event(text):
            return {
                "method": "event",
                "params": {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "id": "part",
                            "messageID": "message",
                            "type": "text",
                            "text": text,
                            "time": {"end": 1},
                        }
                    },
                },
            }
    else:

        def event(text):
            return {
                "method": "event",
                "params": {
                    "event": {
                        "kind": "MessageEvent",
                        "llm_message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": text}],
                        },
                    }
                },
            }

    assert reader.project(event("")) == []
    assert reader.project(event(" \n")) == []
    assert reader.project(event("Completed the requested work.")) == [
        ("assistant_message", {"text": "Completed the requested work."})
    ]


def test_openhands_wrapper_unwraps_visible_events_and_preserves_tool_error(tmp_path):
    reader = NativeObservationReader(tmp_path, "openhands-sdk")

    def wrap(value):
        return reader.project(
            {
                "method": "event",
                "params": {"event": value},
            }
        )

    call = wrap(
        {
            "kind": "ActionEvent",
            "tool_name": "terminal",
            "tool_call_id": "t1",
            "thought": ["hidden"],
            "action": {"kind": "TerminalAction", "command": "pwd"},
        }
    )
    result = wrap(
        {
            "kind": "ObservationEvent",
            "tool_name": "terminal",
            "tool_call_id": "t1",
            "observation": {
                "content": [{"type": "text", "text": "denied"}],
                "is_error": True,
            },
        }
    )
    assert call == [
        (
            "tool_call",
            {"call_id": "t1", "name": "shell", "arguments": {"command": "pwd"}},
        )
    ]
    assert result[0][1]["is_error"] is True
    assert "hidden" not in json.dumps(call)


def test_screenshot_is_an_atif_image_and_not_inline_base64(tmp_path):
    from harbor.agents.lifeworld.content import observation_content

    result = observation_content(
        {
            "content": [
                {"type": "text", "text": "desktop"},
                {"type": "image", "data": "YWJj", "mimeType": "image/png"},
            ]
        },
        tmp_path,
    )
    assert result[0] == {"type": "text", "text": "desktop"}
    assert result[1]["type"] == "image"
    assert (tmp_path / result[1]["source"]["path"]).read_bytes() == b"abc"
    assert "YWJj" not in json.dumps(result)


def test_failed_native_run_preserves_partial_atif_without_fabricating_completion(
    tmp_path,
):
    from types import SimpleNamespace
    from harbor.agents.lifeworld.adapters import LifeWorldCodex

    rows = [
        {
            "method": "item/completed",
            "params": {
                "item": {"type": "agentMessage", "text": "Opening the document"}
            },
        },
        {
            "method": "error",
            "params": {"error": {"message": "process interrupted"}, "willRetry": False},
        },
    ]
    append_raw(tmp_path, "native-events.jsonl", rows)
    append_raw(
        tmp_path,
        "native-events.timing.jsonl",
        [
            {
                "line": i,
                "world_time": AT,
                "host_observed_at": AT,
                "source_id": "fixture-source",
            }
            for i in [1, 2]
        ],
    )
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")
    agent.populate_context_post_run(SimpleNamespace())
    trajectory = json.loads((tmp_path / "trajectory.json").read_text())
    assert len(trajectory["steps"]) == 1
    assert trajectory["steps"][0]["message"] == "Opening the document"
    assert "run_complete" not in (tmp_path / EVENTS_FILENAME).read_text()


def test_openhands_private_think_tool_is_excluded_from_actor_observations(tmp_path):
    reader = NativeObservationReader(tmp_path, "openhands-sdk")
    action = {
        "kind": "ActionEvent",
        "tool_name": "think",
        "tool_call_id": "private",
        "action": {"kind": "ThinkAction", "thought": "private scratchpad"},
    }
    observation = {
        "kind": "ObservationEvent",
        "tool_name": "think",
        "tool_call_id": "private",
        "observation": {"content": [{"type": "text", "text": "private scratchpad"}]},
    }
    assert reader.openhands_event(action) == []
    assert reader.openhands_event(observation) == []


def test_terminal_renders_native_text_blocks_without_inline_images():
    from harbor.agents.lifeworld.content import terminal_text

    result = terminal_text(
        [
            {"type": "text", "text": "Screenshot captured"},
            {"type": "image", "image_urls": ["data:image/png;base64,YWJj"]},
        ]
    )
    assert result == "Screenshot captured\n[image or binary attachment]"
    assert "YWJj" not in result and "image_urls" not in result


def test_terminal_renders_projected_long_text_blocks():
    import hashlib

    from harbor.agents.lifeworld.content import terminal_text

    text = "output starts\n" + "long output\n" * 1000 + "output ends"
    result = terminal_text(
        [{"type": "text", "text": text}, {"type": "text", "text": "next block"}]
    )
    projected, trailing = result.rsplit("\n", 1)
    assert trailing == "next block"
    assert json.loads(projected) == {
        "type": "large_text_observation",
        "characters": len(text),
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "prefix": text[:2048],
        "suffix": text[-512:],
    }


def test_app_function_named_think_is_still_a_visible_business_call(tmp_path):
    reader = NativeObservationReader(tmp_path, "openhands-sdk")
    rows = reader.openhands_event(
        {
            "kind": "ActionEvent",
            "tool_name": "think",
            "tool_call_id": "app-call",
            "action": {"kind": "MCPToolAction", "data": {"order_id": "one"}},
        }
    )
    assert rows == [
        (
            "tool_call",
            {"call_id": "app-call", "name": "think", "arguments": {"order_id": "one"}},
        )
    ]


def test_opencode_preserves_screenshot_attachments_in_tool_observation(tmp_path):
    reader = NativeObservationReader(tmp_path, "opencode")
    event = {
        "type": "message.part.updated",
        "properties": {
            "part": {
                "type": "tool",
                "callID": "screen",
                "tool": "desktop_screenshot",
                "state": {
                    "status": "completed",
                    "input": {},
                    "output": "Captured",
                    "attachments": [
                        {
                            "type": "file",
                            "mime": "image/png",
                            "url": "data:image/png;base64,YWJj",
                        }
                    ],
                },
            }
        },
    }
    started = json.loads(json.dumps(event))
    started["properties"]["part"]["state"] = {"status": "running", "input": {}}
    reader.opencode_event(started)
    rows = reader.opencode_event(event)
    result = rows[-1][1]["output"]
    assert result == [
        {"type": "text", "text": "Captured"},
        {"type": "image", "image_urls": ["data:image/png;base64,YWJj"]},
    ]
    from harbor.agents.lifeworld.content import observation_content

    attachment = observation_content(result, tmp_path)[1]
    assert (tmp_path / attachment["source"]["path"]).read_bytes() == b"abc"
