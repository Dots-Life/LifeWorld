"""Viewer joins recorded input identities, never guesses a wakeup from prose."""

import json

from tests.test_visualize_interaction import run_javascript
from tests.test_visualize_lifeworld_runs import VISUALIZER


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def step(identity, text="", source="agent", calls=None):
    return {
        "step_id": identity,
        "source": source,
        "message": text,
        "timestamp": "2026-10-19T09:00:00+08:00",
        "tool_calls": calls or [],
        "extra": {"time_basis": "world", "native_source_id": f"native-{identity}"},
    }


def fixture(root, harness, steps, native):
    data = {"agent": {"name": harness}, "steps": steps}
    write_rows(root / "user-turns.jsonl", [])
    write_rows(root / "native-host-inputs.jsonl", [])
    write_rows(root / "native-user-delivery.jsonl", [])
    (root / "trajectory.json").write_text(json.dumps(data))
    name = "claude-code.events" if harness == "claude-code" else "native-events"
    write_rows(root / f"{name}.jsonl", native)
    write_rows(
        root / f"{name}.timing.jsonl",
        [{"line": i, "source_id": f"native-{i}"} for i in range(1, len(native) + 1)],
    )
    return data


def test_claude_tool_notice_is_not_actor_or_scheduled_wakeup(tmp_path):
    call = {
        "tool_call_id": "call-1",
        "function_name": "Bash",
        "arguments": {"command": "find /tmp", "run_in_background": True},
    }
    data = fixture(
        tmp_path,
        "claude-code",
        [
            step(1, calls=[call]),
            step(2, "<task-notification>done</task-notification>", "user"),
            step(3, "继续"),
        ],
        [
            {"type": "assistant"},
            {
                "type": "system",
                "subtype": "task_notification",
                "task_id": "background-1",
                "tool_use_id": "call-1",
                "status": "completed",
            },
            {"type": "assistant"},
        ],
    )
    original = (tmp_path / "trajectory.json").read_bytes()
    hint = VISUALIZER._interaction_reader()(data, tmp_path)[2]
    assert hint["origin"] == "background_tool"
    assert hint["call_step_id"] == 1
    assert hint["evidence"] == "claude-code.events.jsonl:2"
    eps = VISUALIZER._load_atif_episodes(tmp_path / "trajectory.json")
    assert eps[-1]["incoming_user_messages"][0]["origin"] == "background_tool"
    assert (tmp_path / "trajectory.json").read_bytes() == original


def test_codex_queue_input_and_actor_reply_use_submission_identity_not_text(tmp_path):
    text = "【定时唤醒】相同内容不是来源证明"
    native = [
        {
            "method": "item/completed",
            "params": {
                "item": {
                    "type": "userMessage",
                    "id": f"message-{i}",
                    "clientId": client,
                }
            },
        }
        for i, client in enumerate(["initial", "actor", "queued"], 1)
    ]
    data = fixture(
        tmp_path, "codex", [step(i, text, "user") for i in range(1, 4)], native
    )
    write_rows(
        tmp_path / "native-host-inputs.jsonl",
        [{"source": "initial_task", "native_message_id": "initial"}],
    )
    write_rows(
        tmp_path / "native-user-delivery.jsonl",
        [
            {
                "status": "submitting",
                "submitted_message_id": "actor",
                "message_id": "actor-message-0",
            }
        ],
    )
    hints = VISUALIZER._interaction_reader()(data, tmp_path)
    assert [hints[i]["origin"] for i in range(1, 4)] == [
        "initial_task",
        "actor",
        "native_session",
    ]


def test_scheduled_trigger_requires_native_origin(tmp_path):
    data = fixture(
        tmp_path,
        "claude-code",
        [step(1, "timer", "user")],
        [
            {
                "type": "user",
                "uuid": "timer",
                "origin": {"kind": "task-notification", "subkind": "scheduled-trigger"},
            }
        ],
    )
    assert (
        VISUALIZER._interaction_reader()(data, tmp_path)[1]["origin"]
        == "scheduled_task"
    )


def test_missing_submission_evidence_does_not_claim_background_input(tmp_path):
    data = fixture(
        tmp_path,
        "codex",
        [step(1, "自动唤醒", "user")],
        [
            {
                "method": "item/completed",
                "params": {
                    "item": {"type": "userMessage", "id": "one", "clientId": "one"}
                },
            }
        ],
    )
    (tmp_path / "native-user-delivery.jsonl").unlink()
    assert VISUALIZER._interaction_reader()(data, tmp_path)[1]["origin"] == "unknown"


def test_system_notification_without_tool_id_does_not_claim_tool_completion(tmp_path):
    data = fixture(
        tmp_path,
        "claude-code",
        [step(1, "notice", "user")],
        [
            {
                "type": "system",
                "subtype": "task_notification",
                "task_id": "one",
                "status": "completed",
            }
        ],
    )
    assert (
        VISUALIZER._interaction_reader()(data, tmp_path)[1]["origin"] == "harness_task"
    )


def test_classified_atif_input_stays_visible_without_optional_delivery_journal(
    tmp_path,
):
    user = step(1, "Check again", "user")
    user["extra"]["message_origin"] = "native_session"
    data = fixture(
        tmp_path,
        "codex",
        [user],
        [
            {
                "method": "item/completed",
                "params": {
                    "item": {"type": "userMessage", "id": "one", "clientId": "one"}
                },
            }
        ],
    )
    (tmp_path / "native-user-delivery.jsonl").unlink()
    assert (
        VISUALIZER._interaction_reader()(data, tmp_path)[1]["origin"]
        == "native_session"
    )


def test_notification_shaped_prose_without_source_is_not_background_evidence(tmp_path):
    fake = "<task-notification><task-id>fake</task-id><status>completed</status><summary>Background command timer</summary></task-notification>"
    fixture(
        tmp_path,
        "claude-code",
        [
            step(1, "initial", "user"),
            step(2, "hello"),
            step(3, fake, "user"),
            step(4, "continue"),
        ],
        [],
    )
    episodes = VISUALIZER._load_atif_episodes(tmp_path / "trajectory.json")
    message = episodes[-1]["incoming_user_messages"][0]
    assert message["origin"] == "unknown"
    assert message["evidence"] == {}
    assert VISUALIZER._user_message_origin(fake) == "unknown"
    assert (
        VISUALIZER._user_message_origin(fake, {"message_origin": "user"})
        == "user"
    )
    assert (
        VISUALIZER._user_message_origin(fake, {"message_origin": "untrusted-role"})
        == "unknown"
    )
    assert (
        VISUALIZER._user_message_origin(fake, {"message_origin": "scheduled_task"})
        == "scheduled_task"
    )


def test_final_delivery_stays_tool_free_before_unrecorded_resume(tmp_path):
    tool = {"tool_call_id": "read", "function_name": "Read", "arguments": {}}
    fixture(
        tmp_path,
        "claude-code",
        [
            step(1, "初始", "user"),
            step(2, "明天再查"),
            step(3, "开始复查", calls=[tool]),
        ],
        [],
    )
    write_rows(
        tmp_path / "user-turns.jsonl",
        [{"turn_id": "finished-turn", "assistant": "明天再查"}],
    )
    eps = VISUALIZER._load_atif_episodes(tmp_path / "trajectory.json")
    assert len(eps) == 2
    assert eps[0]["commands"] == []
    assert eps[0]["source_step_id"] == 2
    assert eps[0]["interaction"]["turn_end"]["turn_id"] == "finished-turn"
    assert not eps[0]["task_complete"]
    assert eps[1]["interaction"] == {"resume_after": 2, "resume_origin": "unrecorded"}
    assert eps[1]["incoming_user_messages"] == []  # No invented timer prompt.


def test_ambiguous_deliveries_are_not_guessed(tmp_path):
    data = fixture(tmp_path, "codex", [step(1, "same"), step(2, "same")], [])
    write_rows(tmp_path / "user-turns.jsonl", [{"turn_id": "one", "assistant": "same"}])
    assert VISUALIZER._interaction_reader()(data, tmp_path) == {}


def test_terminal_completion_survives_final_delivery_boundary(tmp_path):
    data = fixture(tmp_path, "codex", [step(1, "done")], [])
    data["extra"] = {"run_complete": True}
    (tmp_path / "trajectory.json").write_text(json.dumps(data))
    write_rows(tmp_path / "user-turns.jsonl", [{"turn_id": "one", "assistant": "done"}])
    eps = VISUALIZER._load_atif_episodes(tmp_path / "trajectory.json")
    assert eps[-1]["task_complete"] is True


def test_live_index_reads_only_appended_native_records(tmp_path, monkeypatch):
    data = fixture(
        tmp_path,
        "codex",
        [step(1, "queued", "user")],
        [
            {
                "method": "item/completed",
                "params": {
                    "item": {"type": "userMessage", "id": "one", "clientId": "one"}
                },
            }
        ],
    )
    project = VISUALIZER._interaction_reader()
    assert project(data, tmp_path)[1]["origin"] == "native_session"
    module = project.__globals__
    original = module["_user_record"]
    seen = []

    def record(row, *args):
        seen.append(row)
        return original(row, *args)

    monkeypatch.setitem(module, "_user_record", record)
    assert project(data, tmp_path)[1]["origin"] == "native_session"
    assert seen == []
    with (tmp_path / "native-events.jsonl").open("a") as stream:
        stream.write(json.dumps({"method": "ignored"}) + "\n")
    project(data, tmp_path)
    assert len(seen) == 1


def test_openhands_actor_and_opencode_input_have_distinct_evidence(tmp_path):
    for harness, native, identity in [
        (
            "openhands-sdk",
            [
                {
                    "method": "event",
                    "params": {
                        "event": {
                            "kind": "MessageEvent",
                            "id": "actor-event",
                            "sender": "actor-id",
                            "llm_message": {"role": "user"},
                        }
                    },
                }
            ],
            "actor-id",
        ),
        (
            "opencode",
            [
                {
                    "method": "event",
                    "params": {
                        "type": "message.updated",
                        "properties": {"info": {"id": "message", "role": "user"}},
                    },
                },
                {
                    "method": "event",
                    "params": {
                        "type": "message.part.updated",
                        "properties": {
                            "part": {
                                "type": "text",
                                "id": "part",
                                "messageID": "message",
                            }
                        },
                    },
                },
            ],
            "part",
        ),
    ]:
        root = tmp_path / harness
        root.mkdir()
        data = fixture(root, harness, [step(len(native), "hi", "user")], native)
        write_rows(
            root / "native-user-delivery.jsonl",
            [
                {
                    "status": "submitting",
                    "submitted_message_id": identity,
                    "message_id": "actor-message-0",
                }
            ],
        )
        assert (
            VISUALIZER._interaction_reader()(data, root)[len(native)]["origin"]
            == "actor"
        )


def test_rendered_overview_separates_tools_delivery_and_native_input(tmp_path):
    source = VISUALIZER.DETAIL_TEMPLATE
    start = source.index("const USER_ORIGIN_LABELS=")
    end = source.index("function epBody", start)
    run_javascript(
        tmp_path,
        "const e=String;\n"
        + source[start:end]
        + """
const text=interactionBadges({commands:[],plan:'done',interaction:{turn_end:{}}});
assert.ok(!text.includes('工具 0'));
assert.ok(text.includes('本轮答复结束'));
assert.ok(text.includes('不代表业务已完成'));
assert.ok(!text.includes('本轮交付'));
assert.ok(!text.includes('会话可继续'));
assert.ok(text.includes('interaction-delivery'));
assert.ok(interactionBadges({plan:'progress'}).includes('纯文本'));
const background=interactionBadges({commands:[{}],incoming_user_messages:[{origin:'background_tool'}]});
assert.ok(background.includes('后台工具完成通知'));
assert.ok(!background.includes('用户模拟器'));
const resume=interactionBadges({interaction:{resume_after:2,resume_origin:'unrecorded'}});
assert.ok(resume.includes('触发来源未记录'));
assert.ok(resume.includes('interaction-resume'));
""",
    )


def test_interaction_format_invalidates_render_cache(tmp_path):
    source = VISUALIZER.DETAIL_TEMPLATE
    start = source.index("function contentRevision(view)")
    end = source.index("function renderActiveView", start)
    run_javascript(
        tmp_path,
        "let trajectoryMode='rendered',detailRevision=1;\n"
        + source[start:end]
        + "\nconst before=contentRevision('trajectory');trajectoryMode='interactions';assert.notEqual(contentRevision('trajectory'),before);",
    )
