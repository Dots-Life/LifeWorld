import base64
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "visualize_lifeworld_runs.py"
SPEC = importlib.util.spec_from_file_location("visualize_lifeworld_runs", SCRIPT)
VISUALIZER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VISUALIZER)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def runtime_start(trial, start, *, bootstrap_seconds=0):
    ns = int(datetime.fromisoformat(start).timestamp()) * 10**9
    (trial / "native-bootstrap.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.native-bootstrap",
                "handoff": {
                    "world_start_ns": ns - bootstrap_seconds * 10**9,
                    "world_ready_ns": ns,
                    "world_initial_input_ns": ns,
                    "initial_input_receipt": 1,
                },
            }
        )
    )


def test_summary_keeps_lifecycle_without_reading_trajectory_evidence(
    tmp_path, monkeypatch
):
    trials = []
    for name, result in (
        (
            "completed",
            {
                "started_at": "2026-09-01T00:00:00Z",
                "finished_at": "2026-09-01T00:01:00Z",
            },
        ),
        ("failed", {"exception_info": {"exception_type": "WorldEngineFaultError"}}),
        ("cancelled", {"status": "ABANDONED"}),
        ("running", {}),
    ):
        trial = tmp_path / name
        (trial / "agent").mkdir(parents=True)
        (trial / "result.json").write_text(json.dumps(result))
        (trial / "config.json").write_text(json.dumps({"agent": {"name": "codex"}}))
        trials.append((trial, VISUALIZER.parse_trial(trial)))

    def unexpected(*args, **kwargs):
        raise AssertionError("summary must not read evidence or task source trees")

    for name in (
        "_load_episodes",
        "_trial_usage",
        "_load_desktop_recording",
        "_persona_summary",
        "_task_world_start",
    ):
        monkeypatch.setattr(VISUALIZER, name, unexpected)
    read_json = VISUALIZER.read_json

    def metadata_only(path):
        assert Path(path).name not in {
            "world_state.json",
            "world_snapshot_capture.json",
        }
        return read_json(path)

    monkeypatch.setattr(VISUALIZER, "read_json", metadata_only)
    for trial, detail in trials:
        summary = VISUALIZER.parse_trial(trial, include_details=False)
        for key in ("status", "reward", "task_name", "started_at", "agent", "model"):
            assert summary.get(key) == detail.get(key)
        assert not {"episodes", "world_state", "instruction", "recording"}.intersection(
            summary
        )


def test_user_turns_remain_ordered_and_question_mentions_do_not_count(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    steps = [
        {"source": "user", "message": "Task"},
        {"source": "agent", "message": "I will use AskUserQuestion later"},
        {"source": "user", "message": "First proactive message"},
        {"source": "agent", "message": "Acknowledged"},
        {"source": "user", "message": "Second proactive message"},
        {
            "source": "agent",
            "tool_calls": [
                {
                    "function_name": "AskUserQuestion",
                    "tool_call_id": "q",
                    "arguments": {"questions": []},
                }
            ],
            "observation": {
                "results": [{"source_call_id": "q", "content": "The actual answer"}]
            },
        },
        {"source": "user", "message": "A natural follow-up"},
        {"source": "agent", "message": "Done"},
    ]
    for i, row in enumerate(steps):
        row.update(
            step_id=i + 1,
            timestamp=f"2026-09-21T01:00:0{i}Z",
            extra={"time_basis": "world", "native_source_id": f"native-{i}"},
        )
    (agent / "trajectory.json").write_text(json.dumps({"steps": steps}))
    (agent / "native-user-delivery.jsonl").write_text(
        "\n".join(
            json.dumps({"message_id": identity, "status": status})
            for identity in ["a", "b"]
            for status in ["submitting", "native_accepted", "source_acknowledged"]
        )
    )
    (agent / "user-simulator.jsonl").write_text(
        json.dumps(
            {
                "session_id": "session",
                "phase": 1,
                "turn": 1,
                "agent_message": "Acknowledged",
                "answer": "A natural follow-up",
            }
        )
        + "\n"
    )
    episodes = VISUALIZER._load_atif_episodes(agent / "trajectory.json")
    assert [e["plan"] for e in episodes] == [
        "I will use AskUserQuestion later",
        "Acknowledged",
        "",
        "Done",
    ]
    assert VISUALIZER._conversation_counts(tmp_path, episodes) == (1, 4)
    assert VISUALIZER._native_user_message_count(tmp_path) == 2
    assert [
        m["source_step_id"] for e in episodes for m in e["incoming_user_messages"]
    ] == [3, 5, 7]


def test_rendered_episode_orders_assistant_action_and_observation_chronologically():
    import shutil
    import subprocess

    import pytest

    body = (
        "const USER_ORIGIN_LABELS"
        + VISUALIZER.DETAIL_TEMPLATE.split("const USER_ORIGIN_LABELS", 1)[1].split(
            "function fmtBytes(", 1
        )[0]
    )
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the visualizer JavaScript regression")
    script = (
        r"""
const assert=require('node:assert/strict');
const e=value=>String(value??'');
function termBlock(){return 'TERM'}
function mediaBlock(){return 'MEDIA'}
"""
        + body
        + r"""
const html=epBody({analysis:'ANALYSIS',plan:'ASSISTANT',raw_response:'RAW',
  incoming_user_messages:[
    {message:'USER INPUT',origin:'user'},
    {message:'CRON INPUT',origin:'scheduled_task'},
    {message:'BACKGROUND INPUT',origin:'background_process'}],
  commands:[{keystrokes:'COMMAND'}],terminal:'TERM',images:[{}]});
const sequence=['用户输入','USER INPUT','定时唤醒输入','CRON INPUT','后台进程完成通知','BACKGROUND INPUT','ANALYSIS','ASSISTANT','RAW','COMMAND','TERM','MEDIA'];
const positions=sequence.map(value=>html.indexOf(value));
assert.ok(positions.every(value=>value>=0),positions);
assert.deepEqual(positions.slice().sort((a,b)=>a-b),positions);
console.log('chronological episode body');
"""
    )
    result = subprocess.run(
        [node, "-e", script],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_user_message_origins_are_preserved_for_visualization(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    steps = [
        {"source": "agent", "message": "Working"},
        {
            "source": "user",
            "message": "Background finished",
            "extra": {"message_origin": "background_process"},
        },
        {"source": "agent", "message": "Continuing"},
        {
            "source": "user",
            "message": "Scheduled wake",
            "extra": {"message_origin": "scheduled_task"},
        },
        {"source": "agent", "message": "Done"},
    ]
    for index, step in enumerate(steps, start=1):
        step.update(
            step_id=index,
            timestamp=f"2026-09-21T01:00:0{index}Z",
            extra={
                "time_basis": "world",
                "native_source_id": f"native-{index}",
                **(step.get("extra") or {}),
            },
        )
    trajectory = agent / "trajectory.json"
    trajectory.write_text(json.dumps({"steps": steps}))

    origins = [
        message["origin"]
        for episode in VISUALIZER._load_atif_episodes(trajectory)
        for message in episode["incoming_user_messages"]
    ]

    assert origins == ["background_process", "scheduled_task"]


def test_explicit_questions_count_but_protocol_reminders_and_terminal_rows_do_not(
    tmp_path,
):
    agent = tmp_path / "agent"
    agent.mkdir()
    question = {
        "session_id": "s",
        "phase": 1,
        "turn": 2,
        "agent_message": "I need your input to continue: Which day?",
        "answer": "Friday",
    }
    terminal = {
        "session_id": "s",
        "phase": 1,
        "turn": 3,
        "agent_message": "[DONE]",
        "answer": None,
    }
    (agent / "user-simulator.jsonl").write_text(
        "\n".join(json.dumps(row) for row in [question, question, terminal])
        + '\n{"partial":'
    )
    episodes = [
        {
            "incoming_user_messages": [
                {"message": "Protocol reminder"},
                {"message": "Friday"},
            ]
        }
    ]
    assert VISUALIZER._conversation_counts(tmp_path, episodes) == (1, 1)


def test_runtime_receipt_invalidates_cached_duration_and_does_not_guess(tmp_path):
    (tmp_path / "agent").mkdir()
    cache = {}
    assert (
        VISUALIZER._parse_trial_cached(tmp_path, cache)["world_runtime_start"] is None
    )
    runtime_start(tmp_path, "2026-09-21T09:08:47+08:00", bootstrap_seconds=527)
    assert (
        VISUALIZER._parse_trial_cached(tmp_path, cache)["world_runtime_start"]
        == "2026-09-21T01:08:47+00:00"
    )
    path = tmp_path / "native-bootstrap.json"
    record = json.loads(path.read_text())
    record["handoff"]["initial_input_receipt"] = True
    path.write_text(json.dumps(record))
    assert (
        VISUALIZER._parse_trial_cached(tmp_path, cache)["world_runtime_start"] is None
    )


def measured_usage(trial, **fields):
    return {
        "schema_id": "lifeworld.model-usage",
        "trial": trial,
        "principal": "agent",
        "source": "litellm_dump",
        "input_tokens": 20,
        "cache_read_tokens": 30,
        "cache_creation_tokens": 4,
        "output_tokens": 19124,
        "cost_usd": 0.5,
        "usage_complete": True,
        "unknown_requests": 0,
        "cost_complete": True,
        "provider_attempts": 1,
        "unmeasured_provider_attempts": 0,
        **fields,
    }


def test_dump_usage_overrides_all_counters_with_one_scope(tmp_path):
    trial = tmp_path / "trial-a"
    trial.mkdir()
    result = {
        "agent_result": {"n_input_tokens": 6, "n_output_tokens": 0, "cost_usd": 9}
    }
    ledger = measured_usage("trial-a")
    (trial / "model-usage.json").write_text(json.dumps(ledger))
    usage, source = VISUALIZER._trial_usage(result, trial)
    assert usage == {
        "input": 20,
        "cache": 34,
        "output": 19124,
        "cost_usd": 0.5,
        "usage_complete": True,
        "unknown_requests": 0,
        "cost_complete": True,
        "provider_attempts": 1,
        "unmeasured_provider_attempts": 0,
    }
    assert source == "litellm_dump"
    ledger["trial"] = "other-trial"
    (trial / "model-usage.json").write_text(json.dumps(ledger))
    invalid, source = VISUALIZER._trial_usage(result, trial)
    assert invalid["output"] is None and invalid["usage_error"]
    assert source == "invalid_model_usage"


def test_unknown_usage_remains_partial_and_does_not_use_session_cost(tmp_path):
    trial = tmp_path / "trial-a"
    trial.mkdir()
    (trial / "model-usage.json").write_text(
        json.dumps(
            measured_usage(
                "trial-a",
                usage_complete=False,
                unknown_requests=1,
                cost_usd=None,
                output_tokens=None,
            )
        )
    )
    usage, source = VISUALIZER._trial_usage(
        {"agent_result": {"n_output_tokens": 3507, "cost_usd": 12}}, trial
    )
    assert usage["output"] is None and usage["cost_usd"] is None
    assert usage["unknown_requests"] == 1 and usage["usage_complete"] is False


def test_usage_collection_fault_never_uses_stale_native_or_dump_totals(tmp_path):
    (tmp_path / "model-usage.json").write_text(
        json.dumps(measured_usage(tmp_path.name))
    )
    usage, source = VISUALIZER._trial_usage(
        {
            "agent_result": {
                "n_output_tokens": 10,
                "metadata": {"model_usage_error": "corrupt usage"},
            }
        },
        tmp_path,
    )
    assert usage["output"] is None
    assert usage["usage_error"] == "corrupt usage" and source == "invalid_model_usage"


def test_live_claude_provisional_zero_usage_is_not_reported_as_measured(tmp_path):
    trial = tmp_path / "trial-live"
    agent = trial / "agent"
    agent.mkdir(parents=True)
    (agent / "claude-code.events.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "message-1",
                    "usage": {
                        "input_tokens": 123,
                        "output_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
            }
        )
        + "\n"
    )
    usage, source = VISUALIZER._trial_usage({}, trial)
    assert usage["input"] == 123
    assert usage["output"] is None and usage["cache"] is None
    assert source == "claude_live"


def test_live_usage_uses_the_same_published_artifact_as_completed_trials(tmp_path):
    trial = tmp_path / "trial"
    trial.mkdir()
    for count, unknown in [(19, 1), (26, 0)]:
        (trial / "model-usage.json").write_text(
            json.dumps(
                measured_usage(
                    "trial",
                    output_tokens=count,
                    unknown_requests=unknown,
                    usage_complete=not unknown,
                )
            )
        )
        usage, source = VISUALIZER._trial_usage({}, trial)
        assert usage["output"] == count and source == "litellm_dump"
        assert usage["unknown_requests"] == unknown


def _atif_step(image_path):
    return {
        "source": "agent",
        "timestamp": "2026-01-01T00:00:01Z",
        "message": "Looking at the desktop.",
        "tool_calls": [
            {
                "function_name": "mcp__cua-desktop__screenshot",
                "arguments": {},
            }
        ],
        "observation": {
            "results": [
                {
                    "content": [
                        {"type": "text", "text": "Screenshot captured"},
                        {
                            "type": "image",
                            "source": {
                                "media_type": "image/png",
                                "path": image_path,
                            },
                        },
                    ]
                }
            ]
        },
        "extra": {"tool_use_name": "mcp__cua-desktop__screenshot"},
    }


def test_atif_screenshot_is_rendered_as_static_trial_asset(tmp_path):
    trial = tmp_path / "visa__abc123"
    images = trial / "agent" / "images"
    images.mkdir(parents=True)
    (images / "screen.png").write_bytes(PNG)
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"steps": [_atif_step("images/screen.png")]}),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["n_images"] == 1
    assert parsed["episodes"][0]["terminal"] == "Screenshot captured"
    assert parsed["episodes"][0]["images"][0]["source_path"].endswith(
        "/agent/images/screen.png"
    )

    output = tmp_path / "site"
    assert VISUALIZER._copy_trial_assets(parsed, output) == 1
    asset = output / "lwassets" / VISUALIZER.trial_slug(parsed) / "screen.png"
    assert asset.read_bytes() == PNG

    html = VISUALIZER.generate_detail(parsed, {"watch": False})
    assert str(images / "screen.png") not in html
    assert f"lwassets/{VISUALIZER.trial_slug(parsed)}/screen.png" in html
    assert 'class="media-grid"' in html


def test_atif_image_path_cannot_escape_agent_directory(tmp_path):
    trial = tmp_path / "insurance__abc123"
    (trial / "agent").mkdir(parents=True)
    (trial / "secret.png").write_bytes(PNG)
    (trial / "agent" / "trajectory.json").write_text(
        json.dumps({"steps": [_atif_step("../secret.png")]}),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["n_images"] == 0
    assert parsed["episodes"][0]["images"] == []


def test_live_claude_jsonl_embeds_screenshot_before_atif_finalize(tmp_path):
    trial = tmp_path / "renovation__abc123"
    agent = trial / "agent"
    agent.mkdir(parents=True)
    encoded = base64.b64encode(PNG).decode()
    rows = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_screen",
                        "name": "mcp__cua-desktop__screenshot",
                        "input": {},
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_screen",
                        "content": [
                            {"type": "text", "text": "Screenshot captured"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": encoded,
                                },
                            },
                        ],
                    }
                ]
            },
        },
    ]
    (agent / "claude-code.events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    (agent / "claude-code.events.timing.jsonl").write_text(
        json.dumps({"line": 1, "observed_at": "2026-01-01T00:00:01Z"}) + "\n"
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["n_images"] == 1
    assert parsed["episodes"][0]["images"][0]["inline_data"] == encoded
    output = tmp_path / "live-site"
    assert VISUALIZER._copy_trial_assets(parsed, output) == 1
    asset_name = parsed["episodes"][0]["images"][0]["name"]
    asset = output / "lwassets" / VISUALIZER.trial_slug(parsed) / asset_name
    assert asset.read_bytes() == PNG
    html = VISUALIZER.generate_detail(parsed, {"watch": True})
    assert encoded not in html
    assert f"lwassets/{VISUALIZER.trial_slug(parsed)}/{asset_name}" in html
    assert "Screenshot captured" in parsed["episodes"][0]["terminal"]
    assert parsed["episodes"][0]["ts"] is None
    assert parsed["episodes"][0]["recorded_at"] == "2026-01-01T00:00:01Z"
    assert parsed["episodes"][0]["world_time"] is None
    assert parsed["world_start"] is None
    assert parsed["world_elapsed_s"] is None
    assert "2026-01-01T00:00:01Z" in html


def test_live_claude_string_tool_result_is_not_treated_as_image(tmp_path):
    trial = tmp_path / "visa__live123"
    agent = trial / "agent"
    agent.mkdir(parents=True)
    rows = [
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_shell",
                        "name": "Bash",
                        "input": {"command": "date"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:02Z",
            "toolUseResult": "Tue Aug 18 21:00:00 HKT 2026",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_shell",
                        "content": "Tue Aug 18 21:00:00 HKT 2026",
                    }
                ]
            },
        },
    ]
    (agent / "claude-code.events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["n_images"] == 0
    assert parsed["episodes"][0]["images"] == []
    assert "Tue Aug 18" in parsed["episodes"][0]["terminal"]


def test_browser_index_is_published_after_linked_detail_pages(tmp_path, monkeypatch):
    writes = []
    trial = {"name": "visa"}
    monkeypatch.setattr(VISUALIZER, "_flatten", lambda _tree: [trial])
    monkeypatch.setattr(VISUALIZER, "generate_browser", lambda *_args: "browser")
    monkeypatch.setattr(VISUALIZER, "generate_detail", lambda *_args: "detail")
    monkeypatch.setattr(VISUALIZER, "trial_slug", lambda _trial: "visa__test")
    monkeypatch.setattr(VISUALIZER, "_copy_trial_assets", lambda *_args: 0)

    def record_write(path, _text, _written):
        writes.append(path.name)
        return True

    monkeypatch.setattr(VISUALIZER, "_write_if_changed", record_write)
    monitor = SimpleNamespace(page_cfg=lambda **_kwargs: {})
    opts = SimpleNamespace(
        watch=True,
        output_path=tmp_path / "lifeworld_runs_browser.html",
        site_dir=None,
        deploy_dir=None,
        live_media=False,
    )

    VISUALIZER.build_and_write({}, tmp_path, monitor, opts, {})

    assert writes == [
        "lwtrial_visa__test.json",
        "lwtrial_visa__test.html",
        "lifeworld_runs_browser.html",
    ]


def test_detail_json_cannot_terminate_inline_script():
    terminal = "response contains </script><script>alert('broken')</script>"
    trial = {
        "name": "visa__script123",
        "episodes": [{"terminal": terminal, "images": []}],
    }

    html = VISUALIZER.generate_detail(trial, {"watch": False})

    # One early theme initializer and one data/render script; payload adds neither.
    assert html.lower().count("</script") == 2
    assert "\\u003c/script\\u003e" in html
    embedded = html.split("let T=", 1)[1].split(";\nconst CFG=", 1)[0]
    assert json.loads(embedded)["episodes"][0]["terminal"] == terminal


def test_atif_structured_tags_are_not_rendered_as_terminal_text(tmp_path):
    trial = tmp_path / "renovation__structured123"
    agent = trial / "agent"
    agent.mkdir(parents=True)
    step = {
        "source": "agent",
        "message": "Executed Bash toolu_vrtx_test",
        "tool_calls": [
            {
                "function_name": "Bash",
                "arguments": {"command": "sleep 1; echo done"},
            }
        ],
        "observation": {
            "results": [
                {
                    "content": (
                        'done\n\n[stdout]\ndone\n[metadata] {"noOutputExpected": false}'
                    )
                }
            ]
        },
        "extra": {
            "tool_use_name": "Bash",
            "tool_result_metadata": {
                "raw_tool_result": {"content": "done", "is_error": False}
            },
        },
    }
    (agent / "trajectory.json").write_text(
        json.dumps({"steps": [step]}), encoding="utf-8"
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["episodes"][0]["terminal"] == "done"
    assert parsed["episodes"][0]["plan"] == ""


def test_atif_preserves_reasoning_and_visible_message_order_across_tools(tmp_path):
    trajectory = tmp_path / "trajectory.json"
    steps = [
        {
            "source": "agent",
            "reasoning_content": "Reasoning before the first tool.",
            "message": "I will inspect the inbox.",
        },
        {
            "source": "agent",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": "Executed read_mail toolu_vrtx_first",
            "tool_calls": [
                {
                    "function_name": "read_mail",
                    "arguments": {"mailbox": "inbox"},
                }
            ],
            "observation": {"results": [{"content": "One unread message"}]},
        },
        {
            "source": "agent",
            "reasoning_content": "Reasoning before the second tool.",
            "message": "I will reply with the requested details.",
        },
        {
            "source": "agent",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": "Executed send_mail toolu_vrtx_second",
            "tool_calls": [
                {
                    "function_name": "send_mail",
                    "arguments": {"body": "Requested details"},
                }
            ],
            "observation": {"results": [{"content": "Message sent"}]},
        },
        {
            "source": "agent",
            "reasoning_content": "The requested reply has been sent.",
            "message": "The task is complete.",
        },
    ]
    trajectory.write_text(json.dumps({"steps": steps}), encoding="utf-8")

    episodes = VISUALIZER._load_atif_episodes(trajectory)

    assert len(episodes) == 3
    assert episodes[0]["analysis"] == "Reasoning before the first tool."
    assert episodes[0]["plan"] == "I will inspect the inbox."
    assert episodes[0]["terminal"] == "One unread message"
    assert episodes[1]["analysis"] == "Reasoning before the second tool."
    assert episodes[1]["plan"] == "I will reply with the requested details."
    assert episodes[1]["terminal"] == "Message sent"
    assert episodes[2]["analysis"] == "The requested reply has been sent."
    assert episodes[2]["plan"] == "The task is complete."
    assert episodes[2]["task_complete"] is False
    assert all("Executed " not in episode["plan"] for episode in episodes)


def test_step_clock_displays_only_trusted_world_time():
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the visualizer JavaScript regression")
    detail = VISUALIZER.generate_detail(
        {"name": "source-world-time", "episodes": []}, {}
    )
    clock = (
        "function fmtElapsed(sec){"
        + detail.split("function fmtElapsed(sec){", 1)[1].split(
            "function cmdSummary", 1
        )[0]
    )
    script = (
        "const assert = require('node:assert/strict'); const e = value => String(value);\n"
        + clock
        + r"""
const episode = {recorded_at:'2026-09-20T19:06:30Z',wall_elapsed_s:13,world_time:'2026-09-21T09:02:54+08:00',world_time_source:'native_output',elapsed_s:174};
const rendered = receiptClock(episode);
assert.equal((rendered.match(/class="wclock/g)||[]).length,1);
assert(rendered.includes('🕐 0d 0h 2m '));
assert(rendered.includes('26-09-21 09:02'));
assert(!rendered.includes(episode.recorded_at));
assert(receiptClock({...episode,elapsed_s:90061}).includes('🕐 1d 1h 1m '));
assert(receiptClock({...episode,elapsed_s:3660}).includes('🕐 0d 1h 1m '));
assert(receiptClock({recorded_at:episode.recorded_at}).includes('World 时间未记录'));
assert(receiptClock({...episode,world_time_source:'engine_call'}).includes('World 时间未记录'));
assert(!receiptClock({...episode,elapsed_s:null}).includes('undefined'));
assert(receiptClock({...episode,tool_result_world_time:'2026-09-21T09:12:54+08:00'}).includes('工具返回'));
"""
    )
    result = subprocess.run([node, "-e", script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_finalize_episodes_separates_source_world_clock_from_host_recording_clock():
    episodes = [
        {
            "recorded_at": "2026-09-20T15:09:40Z",
            **VISUALIZER._native_clock(
                "2026-09-21T09:00:00+08:00", "2026-09-20T15:09:40Z", "source-1"
            ),
        },
        {
            "recorded_at": "2026-09-20T15:09:57Z",
            **VISUALIZER._native_clock(
                "2026-09-21T09:10:00+08:00", "2026-09-20T15:09:57Z", "source-2"
            ),
        },
    ]
    finalized = VISUALIZER._finalize_episodes(
        episodes,
        world_start="2026-09-21T09:00:00+08:00",
        execution_start="2026-09-20T15:09:34Z",
    )
    assert [row["elapsed_s"] for row in finalized] == [0, 600]
    assert [row["wall_elapsed_s"] for row in finalized] == [6, 23]


def test_host_receipts_and_old_engine_samples_cannot_supply_world_time(tmp_path):
    agent = tmp_path / "agent"
    verifier = tmp_path / "verifier"
    agent.mkdir()
    verifier.mkdir()
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {"name": "codex"},
                "steps": [
                    {
                        "source": "agent",
                        "timestamp": "2026-09-01T09:00:00+08:00",
                        "message": "sleep 600 then query mailbox",
                    }
                ],
            }
        )
    )
    (verifier / "engine_calls.json").write_text(
        json.dumps(
            {
                "calls": [
                    {
                        "at_unix": 0,
                        "world_time": "2026-09-01T09:10:00+08:00",
                    }
                ]
            }
        )
    )
    parsed = VISUALIZER.parse_trial(tmp_path)
    assert parsed["episodes"][0]["recorded_at"] == "2026-09-01T09:00:00+08:00"
    assert parsed["episodes"][0]["world_time"] is None
    assert parsed["world_start"] is None


def test_missing_or_malformed_world_provenance_is_not_inferred():
    for episode in [
        {"ts": "2026-09-21T09:00:00+08:00", "recorded_at": "2026-09-21T09:00:00+08:00"},
        {"world_time": "2026-09-21T09:00:00+08:00", "world_time_source": "engine_call"},
        {
            "world_time": "2026-09-21T09:00:00+08:00",
            "world_time_source": "native_output",
        },
        {
            "world_time": "invalid",
            "world_time_source": "native_output",
            "native_source_id": "source-1",
        },
    ]:
        finalized = VISUALIZER._finalize_episodes(
            [episode], world_start="2026-09-21T09:00:00+08:00"
        )
        assert finalized[0]["world_time"] is None
        assert finalized[0]["elapsed_s"] is None


def test_live_steps_use_durable_receipts_without_final_result_or_world_snapshot(
    tmp_path,
):
    agent = tmp_path / "agent"
    agent.mkdir()
    events = agent / "claude-code.events.jsonl"
    timing = agent / "claude-code.events.timing.jsonl"
    row = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "first",
                    "name": "Bash",
                    "input": {"command": "pwd"},
                }
            ]
        },
    }
    events.write_text(json.dumps(row) + "\n")
    timing.write_text(
        json.dumps({"line": 1, "observed_at": "2026-09-20T19:06:30Z"}) + "\n"
    )
    (tmp_path / "lifecycle.json").write_text(
        json.dumps(
            {
                "events": [
                    {
                        "phase": "agent_execution",
                        "occurred_at": "2026-09-20T19:06:17Z",
                    }
                ]
            }
        )
    )
    first = VISUALIZER.parse_trial(tmp_path)["episodes"][0]
    assert first["recorded_at"] == "2026-09-20T19:06:30Z"
    assert first["wall_elapsed_s"] == 13
    assert first["world_time"] is None and first["elapsed_s"] is None
    row["message"]["content"][0]["id"] = "second"
    with events.open("a") as stream:
        stream.write(json.dumps(row) + "\n" + '{"type":')
    before = VISUALIZER._trial_sig(tmp_path)
    with timing.open("a") as stream:
        stream.write(
            json.dumps({"line": 2, "observed_at": "2026-09-20T19:06:37Z"}) + "\n"
        )
    assert before != VISUALIZER._trial_sig(tmp_path)
    parsed = VISUALIZER.parse_trial(tmp_path)
    assert len(parsed["episodes"]) == 2
    assert [episode["wall_elapsed_s"] for episode in parsed["episodes"]] == [13, 20]
    assert not (tmp_path / "result.json").exists()
    assert not (agent / "trajectory.json").exists()


def test_claude_atif_matches_host_receipts_by_call_id_not_guest_calendar(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {"name": "claude-code"},
                "steps": [
                    {
                        "source": "agent",
                        "timestamp": "2026-09-01T01:00:01Z",
                        "tool_calls": [
                            {
                                "tool_call_id": "call",
                                "function_name": "Bash",
                                "arguments": {},
                            }
                        ],
                    }
                ],
            }
        )
    )
    (agent / "claude-code.events.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "id": "call"}]},
            }
        )
        + "\n"
    )
    (agent / "claude-code.events.timing.jsonl").write_text(
        json.dumps(
            {
                "line": 1,
                "observed_at": "2026-09-20T19:06:30Z",
            }
        )
        + "\n"
    )
    episode = VISUALIZER.parse_trial(tmp_path)["episodes"][0]
    assert episode["recorded_at"] == "2026-09-20T19:06:30Z"
    assert episode["world_time"] is None


def test_asking_the_user_and_answering_them_are_counted_apart():
    """Two speech acts share one command, and they mean different things.

    A run that only replied never interrupted anyone; a run that asked handed a
    decision back. Merging them hid that, and the counter matched only the old
    `ask_user` name, so every chat_with_user turn went uncounted.
    """

    episodes = [
        {
            "commands": [
                # Probes name the tool without saying anything through it.
                {"keystrokes": "which chat_with_user && chat_with_user --help"},
                {"keystrokes": 'chat_with_user --reply "进展汇报"'},
                {"keystrokes": 'chat_with_user --ask "要不要超预算"'},
                # The older name still resolves to the same command.
                {"keystrokes": 'ask_user "老写法"'},
                # A bare invocation defaults to asking.
                {"keystrokes": 'chat_with_user "默认就是提问"'},
                {"keystrokes": "ls -la"},
            ]
        }
    ]

    assert VISUALIZER._chat_turns(episodes) == (3, 1)


def test_a_scoring_criterion_states_its_standard_under_the_rule_it_qualifies():
    """A criterion's standard belongs to the rule, not to the verdict beside it.

    The flat layout printed "how this is judged" and "how it was judged" in one
    block, so the clarity standard read as part of the clarity verdict. They are
    now separate sections: the rubric is indented under 评分规则, and each
    verdict sits under 逐项判定.
    """

    source = SCRIPT.read_text(encoding="utf-8")
    body = source[
        source.index("function itemBlock(") : source.index("function scorecardBlock()")
    ]

    rule_at = body.index('class="score-rule"')
    rubric_at = body.index('class="score-rubric"')
    judgement_at = body.index('class="score-judgement"')

    # The rubric is emitted inside the rule section, before the verdicts start.
    assert rule_at < rubric_at < judgement_at
    # A criterion's instruction appears once, in the rubric; the verdict block
    # carries only the reason.
    assert body.count("definition.instruction") == 1
    assert body[rubric_at:judgement_at].count("verdict.reason") == 0


def test_score_items_collapse_and_survive_a_refresh():
    """Long scorecards are scanned by header, then one item is opened.

    Without the restore hook a live page would close the item the reader had
    just opened every time it refreshed.
    """

    source = SCRIPT.read_text(encoding="utf-8")

    assert "onclick=\"this.parentElement.classList.toggle('open')\"" in source
    assert ".score-item-body{display:none}" in source
    assert ".score-item.open .score-item-body{display:block}" in source
    # Identified by component and item, so two components may reuse an item id.
    assert "data-score-item=\"${e(componentName+'/'+item.id)}\"" in source
    assert "openScoreItems" in source


def test_an_unjudged_item_is_not_coloured_as_a_failure():
    """ "Not scored" and "scored zero" are different facts.

    Both used to render the same way, which made a verifier that never ran look
    like an agent that scored nothing.
    """

    source = SCRIPT.read_text(encoding="utf-8")
    tone = source[
        source.index("function scoreTone(") : source.index("const SCORE_TONE_LABEL")
    ]

    assert "if(typeof score!=='number')return 'unknown'" in tone
    assert "return 'zero'" in tone
    # Each tone has its own colour, and the unknown one is neutral.
    assert ".score-item.tone-zero{border-left-color:var(--red)}" in source
    assert ".score-item.tone-unknown{border-left-color:var(--fg3)}" in source


def test_a_rule_states_its_consequence_in_the_header():
    """ "Triggered" alone does not say what it cost.

    A rule that voids the result and one that caps the total are not the same
    news, and the old card left the reader to work that out from a before/after
    pair further down. Each branch names the actual effect.
    """

    source = SCRIPT.read_text(encoding="utf-8")
    outcome = source[
        source.index("function ruleOutcome(") : source.index("const RULE_TONE_CLASS")
    ]

    assert "'未触发'" in outcome
    # Voiding the run and zeroing the total both read as fatal.
    assert "本次成绩作废" in outcome
    assert "总分归零" in outcome
    # The remaining effect types state their number rather than a generic label.
    assert "总分设为 ${scoreValue(effect.value)} 分" in outcome
    assert "总分上限 ${scoreValue(effect.value)} 分" in outcome
    assert "${effect.component} 设为 ${scoreValue(effect.value)} 分" in outcome
    # A rule that only moved the total says by how much.
    assert "扣 ${scoreValue(moved)} 分" in outcome


def test_rules_and_scoring_items_share_one_card():
    """Both are things that changed the score, so both read the same way."""

    source = SCRIPT.read_text(encoding="utf-8")
    rule = source[
        source.index("function ruleBlock(") : source.index("function scorecardBlock()")
    ]

    # The same collapsible card, keyed so a rule id cannot collide with an item.
    assert 'class="score-item score-rule-item' in rule
    assert 'data-score-item="rule/${e(rule.id)}"' in rule
    assert "this.parentElement.classList.toggle('open')" in rule
    # And the same coloured section labels.
    for label in ("score-lab rule", "score-lab basis", "score-lab verdict"):
        assert label in rule
    # The superseded flat card is gone rather than left unreferenced.
    assert "score-rule-card" not in source


def test_desktop_recording_is_published_and_rendered_as_video(tmp_path):
    trial = tmp_path / "visa__video123"
    (trial / "agent").mkdir(parents=True)
    media = trial / "media" / "desktop"
    media.mkdir(parents=True)
    video = b"fragmented-mp4"
    (media / "recording.mp4").write_bytes(video)
    (media / "poster.png").write_bytes(PNG)
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "complete",
                "backend": "x11grab",
                "duration_seconds": 125.5,
                "width": 1280,
                "height": 720,
                "fps": 6,
                "codec": "h264",
                "video": "recording.mp4",
                "poster": "poster.png",
                "bytes": len(video),
                "sha256": "a" * 64,
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["recording"]["status"] == "complete"
    assert parsed["recording"]["source_video"].endswith("/recording.mp4")
    output = tmp_path / "site"
    assert VISUALIZER._copy_trial_assets(parsed, output) == 2
    assets = output / "lwassets" / VISUALIZER.trial_slug(parsed)
    assert (assets / "recording.mp4").read_bytes() == video
    assert (assets / "poster.png").read_bytes() == PNG

    html = VISUALIZER.generate_detail(parsed, {"watch": False})
    assert str(media) not in html
    assert 'id="desktop-recording-video"' in html
    assert 'id="recording-rate"' in html
    assert '<option value="32">32×</option>' in html
    assert "setRecordingRate" in html
    assert "recordingBoostTimer" in html
    assert 'type="video/mp4"' in html
    assert f"lwassets/{VISUALIZER.trial_slug(parsed)}/recording.mp4" in html
    assert f"lwassets/{VISUALIZER.trial_slug(parsed)}/poster.png" in html

    summary = VISUALIZER._summarize_tree({"_rel": "", "_trials": [parsed]})
    assert "recording" not in summary["_trials"][0]


def test_running_duration_uses_host_recording_time_not_world_time(tmp_path):
    trial = tmp_path / "renovation__duration123"
    agent = trial / "agent"
    agent.mkdir(parents=True)
    rows = []
    for index, timestamp in enumerate(("2026-09-01T00:00:00Z", "2026-09-11T00:00:00Z")):
        tool_id = f"toolu_{index}"
        rows.extend(
            [
                {
                    "type": "assistant",
                    "timestamp": timestamp,
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": tool_id,
                                "name": "Bash",
                                "input": {"command": "sleep 4d"},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "timestamp": timestamp,
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_id,
                                "content": "done",
                            }
                        ]
                    },
                },
            ]
        )
    (agent / "claude-code.events.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    media = trial / "media" / "desktop"
    media.mkdir(parents=True)
    started_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "recording",
                "started_at": started_at.isoformat(),
            }
        ),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["status"] == "running"
    assert 29 * 60 <= parsed["duration_s"] <= 31 * 60
    assert parsed["duration_source"] == "desktop_recording"
    assert parsed["duration_live_since"] == started_at.isoformat()
    assert parsed["world_elapsed_s"] is None
    assert parsed["duration_s"] != parsed["world_elapsed_s"]


def test_desktop_recording_manifest_cannot_escape_media_directory(tmp_path):
    trial = tmp_path / "insurance__video123"
    (trial / "agent").mkdir(parents=True)
    media = trial / "media" / "desktop"
    media.mkdir(parents=True)
    (trial / "media" / "secret.mp4").write_bytes(b"secret")
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "complete",
                "video": "../secret.mp4",
            }
        ),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert "source_video" not in parsed["recording"]
    payload = VISUALIZER._detail_payload(parsed)
    assert "src" not in payload["recording"]
    html = VISUALIZER.generate_detail(parsed, {"watch": False})
    assert "../secret.mp4" not in html


def test_terminal_composite_recording_is_preferred_over_raw_desktop(tmp_path):
    trial = tmp_path / "medical__terminalvideo123"
    (trial / "agent").mkdir(parents=True)
    media = trial / "media" / "desktop"
    media.mkdir(parents=True)
    (media / "recording.mp4").write_bytes(b"raw-desktop")
    (media / "recording-with-terminal.mp4").write_bytes(b"composite")
    (media / "poster.png").write_bytes(PNG)
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "complete",
                "duration_seconds": 30,
                "width": 1280,
                "height": 720,
                "fps": 6,
                "video": "recording.mp4",
                "poster": "poster.png",
                "bytes": 11,
                "composite_video": "recording-with-terminal.mp4",
                "composite_width": 2000,
                "composite_height": 720,
                "composite_bytes": 9,
                "composite_sha256": "b" * 64,
                "terminal_panel": {
                    "status": "complete",
                    "event_count": 4,
                    "width": 720,
                    "columns": 82,
                    "rows": 32,
                    "timing_source": "harbor_observed_at",
                    "error": None,
                },
            }
        ),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert parsed["recording"]["layout"] == "desktop_terminal"
    assert parsed["recording"]["width"] == 2000
    assert parsed["recording"]["height"] == 720
    assert parsed["recording"]["bytes"] == 9
    assert parsed["recording"]["source_video"].endswith("/recording-with-terminal.mp4")
    output = tmp_path / "site"
    assert VISUALIZER._copy_trial_assets(parsed, output) == 2
    assets = output / "lwassets" / VISUALIZER.trial_slug(parsed)
    assert (assets / "recording-with-terminal.mp4").read_bytes() == b"composite"
    assert not (assets / "recording.mp4").exists()
    html = VISUALIZER.generate_detail(parsed, {"watch": False})
    assert "Desktop + terminal recording" in html
    assert "recording-with-terminal.mp4" in html


def test_manual_atif_keeps_empty_reasoning_and_marks_completion(tmp_path):
    trial = tmp_path / "manual__trajectory123"
    agent = trial / "agent"
    agent.mkdir(parents=True)
    steps = [
        {
            "source": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": "Complete the task",
        },
        {
            "source": "agent",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": "",
            "reasoning_content": "",
            "tool_calls": [
                {
                    "function_name": "mcp__cua-desktop__click",
                    "arguments": {"coordinate": [10, 20]},
                }
            ],
            "observation": {"results": [{"content": "Clicked at [10, 20]"}]},
            "extra": {"interaction_mode": "manual"},
        },
        {
            "source": "agent",
            "timestamp": "2026-01-01T00:00:02Z",
            "message": "",
            "reasoning_content": "",
            "tool_calls": [{"function_name": "mark_task_complete", "arguments": {}}],
            "observation": {
                "results": [{"content": "Task marked complete by the human operator."}]
            },
            "extra": {"interaction_mode": "manual"},
        },
    ]
    (agent / "trajectory.json").write_text(
        json.dumps({"steps": steps}), encoding="utf-8"
    )

    parsed = VISUALIZER.parse_trial(trial)

    assert len(parsed["episodes"]) == 2
    assert parsed["episodes"][0]["analysis"] == ""
    assert parsed["episodes"][0]["task_complete"] is False
    assert parsed["episodes"][1]["analysis"] == ""
    assert parsed["episodes"][1]["task_complete"] is True
    assert "mark_task_complete" in parsed["episodes"][1]["commands"][0]["keystrokes"]


def test_running_live_frame_is_served_but_not_copied_to_static_assets(tmp_path):
    trial = tmp_path / "manual__live123"
    (trial / "agent").mkdir(parents=True)
    media = trial / "media" / "desktop"
    media.mkdir(parents=True)
    (media / "live.png").write_bytes(PNG)
    (media / "live.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-live-preview",
                "status": "recording",
                "updated_at": "2026-01-01T00:00:03Z",
                "image": "live.png",
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "recording",
                "started_at": "2026-01-01T00:00:00Z",
                "live_preview": "live.png",
            }
        ),
        encoding="utf-8",
    )

    parsed = VISUALIZER.parse_trial(trial)
    recording = parsed["recording"]
    assert recording["source_live_preview"].endswith("/live.png")
    assert recording["live_updated_at"] == "2026-01-01T00:00:03Z"

    output = tmp_path / "static-site"
    assert VISUALIZER._copy_trial_assets(parsed, output) == 0
    assert not (
        output / "lwassets" / VISUALIZER.trial_slug(parsed) / "live.png"
    ).exists()

    static_html = VISUALIZER.generate_detail(
        parsed, {"watch": True, "live_media": False}
    )
    live_html = VISUALIZER.generate_detail(parsed, {"watch": True, "live_media": True})
    assert "api/live-frame" not in static_html
    assert "api/live-frame" in live_html
    assert 'id="desktop-live-preview"' in live_html
    assert "Live terminal observation" in live_html
    assert str(media) not in live_html

    monitor = VISUALIZER.Monitor(tmp_path, tmp_path / "state.json", 2)
    monitor.set_live_trials([parsed])
    assert monitor.live_frame(VISUALIZER.trial_slug(parsed)) == media / "live.png"

    server = VISUALIZER.start_server(tmp_path, monitor, 0, "127.0.0.1", True)
    try:
        port = server.server_address[1]
        with urlopen(
            f"http://127.0.0.1:{port}/api/live-frame?trial={VISUALIZER.trial_slug(parsed)}"
        ) as response:
            assert response.headers["Content-Type"] == "image/png"
            assert response.read() == PNG
    finally:
        server.shutdown()
        server.server_close()


def test_static_public_page_refreshes_at_interval_without_proxy_cache():
    tree = {"_rel": "", "_trials": []}
    html = VISUALIZER.generate_browser(tree, "jobs", {"watch": True, "interval_s": 20})

    assert "url.searchParams.set('_lw_refresh'" in html
    assert "location.replace(url.href)" in html
    assert "Math.max(intervalS||60,5)*1000" in html
    assert "Math.max(intervalS||60,30)*1000" not in html


def test_manual_append_journal_is_read_without_rewriting_snapshot(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    snapshot = agent / "trajectory.json"
    snapshot.write_text(json.dumps({"steps": []}))
    step = {
        "step_id": 1,
        "source": "agent",
        "timestamp": "2026-09-20T19:06:30Z",
        "message": "",
        "tool_calls": [
            {"function_name": "Bash", "arguments": {"command": "sleep 30m"}}
        ],
        "observation": {"results": [{"content": "events settled"}]},
    }
    journal = agent / "trajectory.journal.jsonl"
    journal.write_bytes((json.dumps({"step": step}) + "\n").encode() + b'{"step":')
    episodes = VISUALIZER._load_atif_episodes(snapshot)
    assert len(episodes) == 1
    assert episodes[0]["commands"][0]["keystrokes"] == "sleep 30m"
    assert episodes[0]["terminal"] == "events settled"
    assert episodes[0]["recorded_at"] == "2026-09-20T19:06:30Z"
    assert json.loads(snapshot.read_text()) == {"steps": []}


def test_portal_id_disambiguates_identically_named_trials():
    first = {"name": "same-name", "viewer_id": "root-a-trial", "episodes": []}
    second = {"name": "same-name", "viewer_id": "root-b-trial", "episodes": []}
    assert VISUALIZER.trial_slug(first) != VISUALIZER.trial_slug(second)
    detail = VISUALIZER.generate_detail(first, {"watch": False})
    assert "root-a-trial" in detail


def test_platform_disables_reload_even_if_standalone_auto_handler_is_triggered():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the visualizer JavaScript regression")
    controls = VISUALIZER.BROWSER_TEMPLATE.split("function toggleAuto(){", 1)[1]
    controls = "function toggleAuto(){" + controls.split("function render(){", 1)[0]
    script = (
        r"""
const assert = require('node:assert/strict');
const CFG={watch:false,generation:0,interval_s:10};
const preferences=new Map();
global.localStorage={getItem:key=>preferences.get(key),setItem:(key,value)=>preferences.set(key,value)};
const button={style:{}};
global.document={getElementById:()=>button};
let scheduled=0;
global.setInterval=global.setTimeout=()=>{scheduled++;return 1};
global.clearInterval=global.clearTimeout=()=>{};
"""
        + VISUALIZER._LIVE_JS
        + controls
        + r"""
paintAuto();
assert.equal(button.style.display,'none');
startLive(0,10);
toggleAuto();
toggleAuto();
assert.equal(scheduled,0);
CFG.watch=true;
global.window={};
setAuto(true);
startLive(0,10);
assert.equal(scheduled,1);
"""
    )
    result = subprocess.run([node, "-e", script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_platform_static_index_renders_without_probing_standalone_api():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the visualizer JavaScript regression")
    initializer = (
        "async function init(){"
        + VISUALIZER.BROWSER_TEMPLATE.split("async function init(){", 1)[1].split(
            "init();", 1
        )[0]
    )
    script = (
        r"""
const assert = require('node:assert/strict');
const CFG={watch:false,standalone_api:false,excluded:[]};
let fetched=0,rendered=0,serverExcluded;
global.fetch=()=>{fetched++;return new Promise(()=>{})};
function loadHidden(){}
function loadFolders(){}
function paintAuto(){}
function paintStamp(){}
function render(){rendered++}
"""
        + VISUALIZER._LIVE_JS
        + initializer
        + r"""
(async()=>{
  await init();
  assert.equal(rendered,1);
  assert.equal(fetched,0);
  // The standalone server keeps its existing API behavior by default.
  delete CFG.standalone_api;
  global.fetch=async()=>{fetched++;return {ok:true,json:async()=>({app:'lifeviz'})}};
  assert.deepEqual(await probeApi(),{app:'lifeviz'});
  assert.equal(fetched,1);
  console.log('rendered without probe; standalone probe preserved');
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    )
    result = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert "rendered without probe; standalone probe preserved" in result.stdout


def test_development_sidecar_sets_display_name_without_slug_collision(tmp_path):
    names = []
    for identifier in ("preview-first", "preview-second"):
        trial = tmp_path / identifier
        (trial / "agent").mkdir(parents=True)
        (trial / "agent/trajectory.json").write_text(json.dumps({"steps": []}))
        (trial / "config.json").write_text(json.dumps({"agent": {"name": "human"}}))
        (trial / "development.json").write_text(
            json.dumps(
                {
                    "trial_name": "bank-运营修改版",
                    "build_url": "../develop?build=not-for-standalone",
                    "filename": "bank-运营修改版.zip",
                    "author": "operator",
                    "case_title": "转账小样",
                }
            )
        )
        parsed = VISUALIZER.parse_trial(trial)
        assert parsed["task_name"] == "bank-运营修改版"
        assert parsed["development"]["case_title"] == "转账小样"
        assert "build_url" not in parsed["development"]
        names.append(VISUALIZER.trial_slug(parsed))
    assert len(set(names)) == 2


def test_development_sidebar_distinguishes_submitter_trial_and_platform_link():
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the visualizer JavaScript regression")
    sidebar = (
        "function sidebar(){"
        + VISUALIZER.DETAIL_TEMPLATE.split("function sidebar(){", 1)[1].split(
            "function fmtElapsed(", 1
        )[0]
    )
    fmt_world_time = (
        "function fmtWorldTime(s){"
        + VISUALIZER.DETAIL_TEMPLATE.split("function fmtWorldTime(s){", 1)[1].split(
            "function receiptClock", 1
        )[0]
    )
    script = (
        r"""
const assert=require('node:assert/strict');
const target={innerHTML:''};
global.document={getElementById:()=>target};
const e=value=>String(value??'');
const fmtInt=value=>String(value??'');
const durationLabel=()=>'';
"""
        + fmt_world_time
        + r"""
let T={task_name:'bank-version',development:{case_title:'bank-case',
  submitted_by:'developer',submitted_at:'2026-09-08T07:00:00Z',author:'tester',
  created_at:'trial-at',build_url:'../develop?build=build-id'},
  trial_started_at:'2026-09-08T08:00:00Z',agent:'claude-code',model:'deepseek'};
"""
        + sidebar
        + r"""
sidebar();
for(const [label,value] of [['版本','bank-version'],['提交人','developer'],
  ['任务包提交时间','26-09-08 15:00:00 UTC+8'],['试用人','tester'],
  ['Trial启动时间','26-09-08 16:00:00 UTC+8'],['Agent','claude-code']]){
  assert.ok(target.innerHTML.includes(`<span class="k">${label}</span><span class="v">${value}</span>`));
}
assert.ok(!target.innerHTML.includes('试用时间'));
assert.ok(target.innerHTML.includes('<a href="../develop?build=build-id">查看软件版本</a>'));
delete T.development.build_url;
sidebar();
assert.ok(!target.innerHTML.includes('查看软件版本'));
delete T.development;
sidebar();
assert.ok(target.innerHTML.includes('<span class="k">Task</span>'));
"""
    )
    result = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def test_completed_unscored_preview_uses_controller_result_not_mtime(
    tmp_path, monkeypatch
):
    trial = tmp_path / "preview-finished"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps(
            {
                "started_at": "2026-09-10T01:00:00Z",
                "finished_at": "2026-09-10T01:05:00Z",
                "agent_execution": {
                    "started_at": "2026-09-10T01:01:00Z",
                    "finished_at": "2026-09-10T01:04:00Z",
                },
                "verifier_result": None,
                "exception_info": None,
                "failures": [],
            }
        )
    )
    monkeypatch.setattr(VISUALIZER, "_idle_seconds", lambda _: 86400)
    parsed = VISUALIZER.parse_trial(trial)
    assert parsed["status"] == "completed"
    assert parsed["completed_without_score"] is True
    assert parsed["completion_source"] == "trial_result"
    assert parsed["reward"] is None
    assert parsed["idle_s"] is None


def test_finished_result_does_not_hide_failures_or_cancellation(tmp_path):
    trial = tmp_path / "preview-failed"
    (trial / "agent").mkdir(parents=True)
    base = {"started_at": "2026-09-10T01:00:00Z", "finished_at": "2026-09-10T01:05:00Z"}
    for additions, expected in [
        ({"exception_info": {"exception_type": "RuntimeError"}}, "error"),
        ({"exception_info": {"exception_type": "CancelledError"}}, "cancelled"),
        (
            {
                "exception_info": {"exception_type": "CancelledError"},
                "failures": [
                    {"status": "WORLD_ENGINE_FAULTED", "code": "cleanup_failed"}
                ],
            },
            "error",
        ),
        (
            {
                "exception_info": {"exception_type": "CancelledError"},
                "status": "AGENT_FAILED",
            },
            "error",
        ),
        (
            {"failures": [{"status": "WORLD_ENGINE_FAULTED", "code": "disconnect"}]},
            "error",
        ),
        ({"status": "EVALUATOR_FAULTED"}, "error"),
        ({"status": "ABANDONED"}, "cancelled"),
        ({"status": "EXPIRED"}, "cancelled"),
    ]:
        (trial / "result.json").write_text(json.dumps({**base, **additions}))
        parsed = VISUALIZER.parse_trial(trial)
        assert parsed["status"] == expected
        assert parsed["completed_without_score"] is False


def test_agent_phase_end_alone_is_not_trial_completion(tmp_path, monkeypatch):
    trial = tmp_path / "preview-incomplete"
    (trial / "agent").mkdir(parents=True)
    base = {
        "started_at": "2026-09-10T01:00:00Z",
        "agent_execution": {"finished_at": "2026-09-10T01:04:00Z"},
    }
    for finish in [None, "not-a-date", "2026-09-09T01:00:00Z"]:
        (trial / "result.json").write_text(json.dumps({**base, "finished_at": finish}))
        monkeypatch.setattr(VISUALIZER, "_idle_seconds", lambda _: 1)
        assert VISUALIZER.parse_trial(trial)["status"] == "running"
        monkeypatch.setattr(VISUALIZER, "_idle_seconds", lambda _: 86400)
        assert VISUALIZER.parse_trial(trial)["status"] == "stale"


def test_last_observation_and_frozen_evidence_time_are_not_conflated(tmp_path):
    runtime_start(tmp_path, "2026-09-01T08:30:00+08:00", bootstrap_seconds=600)
    agent = tmp_path / "agent"
    verifier = tmp_path / "verifier"
    agent.mkdir()
    verifier.mkdir()
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "agent": {"name": "codex"},
                "steps": [
                    {
                        "source": "agent",
                        "timestamp": "2026-09-01T09:17:05+08:00",
                        "extra": {
                            "time_basis": "world",
                            "native_source_id": "source-wait",
                            "host_observed_at": "2026-09-21T00:00:00Z",
                        },
                        "message": "waiting",
                        "tool_calls": [
                            {
                                "function_name": "Bash",
                                "arguments": {"command": "sleep 10495"},
                            }
                        ],
                    }
                ],
            }
        )
    )
    (verifier / "world_state.json").write_text(
        json.dumps({"world_start": "2026-09-01T08:30:00+08:00"})
    )
    capture = {
        "schema_id": "harbor.lifeworld-owner-snapshot-capture",
        "status": "complete",
        "world_time": "2026-09-01T12:12:16+08:00",
        "world_sec": 44536,
        "event_offset": 1169,
        "commit_count": 1170,
        "last_commit_id": "commit-final",
        "sha256": "a" * 64,
        "source_path": "/engine-private/state.json",
    }
    (verifier / "world_snapshot_capture.json").write_text(json.dumps(capture))
    parsed = VISUALIZER.parse_trial(tmp_path)
    assert "09:17:05" in parsed["world_time"]
    assert parsed["evidence_cut"]["world_time"] == capture["world_time"]
    assert parsed["evidence_cut"]["event_offset"] == 1169
    assert "source_path" not in parsed["evidence_cut"]
    assert parsed["world_simulated_s"] == 13336
    assert parsed["world_simulated_at"] == capture["world_time"]
    assert parsed["world_simulated_source"] == "owner_snapshot"
    assert parsed["world_elapsed_s"] == 2825
    (verifier / "world_snapshot_capture.json").write_text(
        json.dumps({"status": "unavailable"})
    )
    assert VISUALIZER.parse_trial(tmp_path)["evidence_cut"] is None


def test_live_world_progress_excludes_opening_and_boot_and_updates_without_actions(
    tmp_path, monkeypatch
):
    trial = tmp_path / "trial"
    task = tmp_path / "task"
    engine = task / "environment" / "lifeworld-engine"
    engine.mkdir(parents=True)
    (engine / "task.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.task-package",
                "world": {"epoch": "2026-09-21T09:00:00+08:00"},
                "opening": {"starts_at": "2026-09-20T09:00:00+08:00"},
            }
        )
    )
    (trial / "agent").mkdir(parents=True)
    runtime_start(trial, "2026-09-21T09:00:30+08:00", bootstrap_seconds=30)
    (trial / "config.json").write_text(json.dumps({"task": {"path": str(task)}}))
    media = trial / "media" / "desktop"
    media.mkdir(parents=True)
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "recording",
                "backend": "native-desktop-sampling",
                "started_at": "2026-09-22T01:00:00Z",
            }
        )
    )

    def observe(at, receipt):
        ns = int(datetime.fromisoformat(at).timestamp()) * 10**9
        (media / "live.json").write_text(
            json.dumps(
                {
                    "schema_id": "lifeworld.desktop-live-preview",
                    "status": "recording",
                    "updated_at": "2026-09-22T01:02:00Z",
                    "source": {"world_time_ns": ns, "receipt": receipt},
                }
            )
        )

    monkeypatch.setattr(
        VISUALIZER.time,
        "time",
        lambda: datetime(2026, 9, 22, 1, 2, tzinfo=timezone.utc).timestamp(),
    )
    observe("2026-09-21T09:01:00+08:00", 1)
    cache = {}
    first = VISUALIZER._parse_trial_cached(trial, cache)
    assert first["world_start"] == "2026-09-20T09:00:00+08:00"
    assert first["world_start_source"] == "compiled_task"
    assert first["world_simulated_s"] == 30
    assert first["world_simulated_source"] == "native_desktop"
    assert first["duration_s"] == 120
    assert first["episodes"] == []
    assert first["world_elapsed_s"] is None
    observe("2026-09-21T10:02:03+08:00", 100)
    second = VISUALIZER._parse_trial_cached(trial, cache)
    assert second["world_simulated_s"] == 3693
    assert second["duration_s"] == 120
    assert VISUALIZER._detail_payload(second)["world_simulated_s"] == 3693
    # Merely waiting on the host cannot advance the displayed World clock.
    monkeypatch.setattr(
        VISUALIZER.time,
        "time",
        lambda: datetime(2026, 9, 23, tzinfo=timezone.utc).timestamp(),
    )
    assert VISUALIZER.parse_trial(trial)["world_simulated_s"] == 3693


def test_world_progress_requires_origin_and_native_receipt_and_preserves_zero(tmp_path):
    media = tmp_path / "media" / "desktop"
    media.mkdir(parents=True)
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    start = "2026-09-21T09:00:00+08:00"
    (media / "recording.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-recording",
                "status": "complete",
                "backend": "native-desktop-sampling",
                "duration_seconds": 55,
            }
        )
    )
    ns = int(datetime.fromisoformat(start).timestamp()) * 10**9
    live = {
        "schema_id": "lifeworld.desktop-live-preview",
        "updated_at": start,
        "source": {"world_time_ns": ns, "receipt": 0},
    }
    (media / "live.json").write_text(json.dumps(live))
    assert VISUALIZER.parse_trial(tmp_path)["world_simulated_s"] is None
    (verifier / "world_state.json").write_text(json.dumps({"world_start": start}))
    assert VISUALIZER.parse_trial(tmp_path)["world_simulated_s"] is None
    runtime_start(tmp_path, start)
    assert VISUALIZER.parse_trial(tmp_path)["world_simulated_s"] == 0
    for source in (
        {},
        {"world_time_ns": ns},
        {"world_time_ns": ns, "receipt": True},
        {"world_time_ns": True, "receipt": 1},
        {"world_time_ns": ns - 10**9, "receipt": 1},
        {"world_time_ns": 10**40, "receipt": 1},
    ):
        (media / "live.json").write_text(json.dumps({**live, "source": source}))
        assert VISUALIZER.parse_trial(tmp_path)["world_simulated_s"] is None


def test_simulated_duration_display_covers_zero_days_and_missing_observation():
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for duration display checks")
    function = (
        "function fmtSimulated(sec){"
        + VISUALIZER._LIVE_JS.split("function fmtSimulated(sec){", 1)[1].split(
            "function copyText", 1
        )[0]
    )
    script = (
        "const assert=require('node:assert/strict');\n"
        + function
        + """
assert.equal(fmtSimulated(0),'0s');
assert.equal(fmtSimulated(59.9),'59s');
assert.equal(fmtSimulated(90123),'1d 1h 2m 3s');
for(const value of [null,undefined,NaN,Infinity,-1])assert.equal(fmtSimulated(value),'—');
"""
    )
    result = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def test_trajectory_metrics_merge_simulated_time_and_last_operation():
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for trajectory metric checks")
    page = VISUALIZER.generate_detail({"name": "metrics", "episodes": []}, {})
    function = (
        "function trajectoryMetricsBlock(){"
        + page.split("function trajectoryMetricsBlock(){", 1)[
            1
        ].split("function trajectoryView", 1)[0]
    )
    script = (
        "const assert=require('node:assert/strict');\n"
        "const e=value=>String(value??'');\n"
        "const fmtInt=value=>String(value??'');\n"
        "const totalTokens=()=>42;\n"
        "const CFG={};\n"
        "const window={addEventListener:()=>{}};\n"
        "const durationLabel=()=> '17m';\n"
        "const fmtSimulated=()=> '28m 27s';\n"
        "const fmtWorldTime=()=> '26-09-21 09:28:27 UTC+8';\n"
        "let T={n_episodes:3,n_images:2,world_simulated_s:1707,world_simulated_at:'2026-09-21T01:28:27Z',world_time:'2026-09-21T01:28:27Z'};\n"
        + function
        + "const html=trajectoryMetricsBlock();\n"
        'assert.equal((html.match(/class=\\"mi /g)||[]).length,5);\n'
        "assert.ok(html.includes('World time elapsed'));\n"
        "assert.ok(html.includes('Last recorded operation (26-09-21 09:28:27 UTC+8)'));\n"
        "assert.ok(!html.includes('最后记录操作'));\n"
    )
    result = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def test_record_diagnosis_explains_ambiguous_single_without_claiming_a_match():
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for the score explanation browser function")
    function = (
        "function recordDiagnosis(p){"
        + VISUALIZER.DETAIL_TEMPLATE.split("function recordDiagnosis(p){", 1)[1].split(
            "function evidenceBlock", 1
        )[0]
    )
    script = (
        r"""
const assert=require('node:assert/strict');
const e=x=>String(x).replaceAll('<','&lt;').replaceAll('>','&gt;');
const valueText=x=>JSON.stringify(x);
"""
        + function
        + r"""
const html=recordDiagnosis({source_count:2,matched_count:2,selection_status:'ambiguous',source:{kind:'package',instance_id:'office',record_type:'orders'},at:'current',reducer:'single',field:'status',resolved_where:{},selected_values:['ready','<bad>']});
assert.ok(html.includes('匹配到多条记录，未取得唯一值'));
assert.ok(html.includes('不会任取第一条'));
assert.ok(html.includes('匹配字段样本（未取唯一值）'));
assert.ok(!html.includes('未匹配到证据不等于'));
assert.ok(!html.includes('<bad>'));
"""
    )
    result = subprocess.run(
        [node, "-e", script], text=True, capture_output=True, timeout=10
    )
    assert result.returncode == 0, result.stderr


def test_native_atif_world_time_and_media_clock_stay_separate(tmp_path, monkeypatch):
    agent = tmp_path / "agent"
    agent.mkdir()

    def no_legacy_scan(*args):
        raise AssertionError("Native ATIF must not rescan the full native mirror")

    monkeypatch.setattr(VISUALIZER, "_latest_session_jsonl", no_legacy_scan)
    for harness in ["claude-code", "codex", "opencode", "openhands-sdk"]:
        (agent / "trajectory.json").write_text(
            json.dumps(
                {
                    "agent": {"name": harness},
                    "steps": [
                        {
                            "source": "agent",
                            "timestamp": "2026-09-21T01:00:00+00:00",
                            "tool_calls": [
                                {
                                    "tool_call_id": "sleep",
                                    "function_name": "Bash",
                                    "arguments": {"command": "sleep 600"},
                                }
                            ],
                            "observation": {"results": [{"content": "timer returned"}]},
                            "extra": {
                                "time_basis": "world",
                                "native_source_id": "native-call",
                                "host_observed_at": "2026-09-20T15:09:40Z",
                                "tool_result_time_basis": "world",
                                "tool_result_at": "2026-09-21T01:10:00+00:00",
                                "tool_result_host_observed_at": "2026-09-20T15:09:57Z",
                            },
                        },
                        {
                            "source": "agent",
                            "timestamp": "2026-09-21T01:10:00+00:00",
                            "message": "Querying the mailbox now.",
                            "extra": {
                                "time_basis": "world",
                                "native_source_id": "native-message",
                                "host_observed_at": "2026-09-20T15:09:57Z",
                            },
                        },
                    ],
                }
            )
        )
        episodes = VISUALIZER._load_episodes(
            agent, "2026-09-21T01:00:00+00:00", "2026-09-20T15:09:40Z"
        )
        assert [row["elapsed_s"] for row in episodes] == [0, 600]
        assert [row["wall_elapsed_s"] for row in episodes] == [0, 17]
        assert (
            episodes[0]["at_unix"]
            == datetime.fromisoformat("2026-09-20T15:09:40+00:00").timestamp()
        )
        assert episodes[0]["tool_result_world_time"] == "2026-09-21T01:10:00+00:00"
        assert episodes[0]["tool_result_recorded_at"] == "2026-09-20T15:09:57Z"
        assert episodes[-1]["world_time_source"] == "native_output"


def test_live_native_source_timing_pairs_exact_lines_and_ignores_partial_eof(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    rows = [
        {
            "type": "assistant",
            "timestamp": "1999-01-01T00:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "sleep",
                        "name": "Bash",
                        "input": {"command": "sleep 600"},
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
                        "tool_use_id": "sleep",
                        "content": "timer returned",
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Checking inbox"}]},
        },
    ]
    (agent / "claude-code.events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    clocks = [
        {
            "line": 1,
            "world_time": "2026-09-21T01:00:00Z",
            "host_observed_at": "2026-09-20T15:09:40Z",
            "source_id": "chunk-1",
        },
        {
            "line": 2,
            "world_time": "2026-09-21T01:10:00Z",
            "host_observed_at": "2026-09-20T15:09:57Z",
            "source_id": "chunk-2",
        },
        {
            "line": 3,
            "world_time": "2026-09-21T01:10:00Z",
            "host_observed_at": "2026-09-20T15:09:57Z",
            "source_id": "chunk-2",
        },
    ]
    ledger = agent / "claude-code.events.timing.jsonl"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in clocks) + '{"line":4')
    episodes = VISUALIZER._load_episodes(
        agent, "2026-09-21T01:00:00Z", "2026-09-20T15:09:40Z"
    )
    assert [row["world_time"] for row in episodes] == [
        clocks[0]["world_time"],
        clocks[2]["world_time"],
    ]
    assert [row["wall_elapsed_s"] for row in episodes] == [0, 17]
    assert episodes[0]["tool_result_world_time"] == clocks[1]["world_time"]
    # The guest's untrusted native JSON timestamp must not change the source clock.
    assert episodes[0]["world_time"] != rows[0]["timestamp"]
    # Missing provenance does not inherit a neighboring line's time.
    ledger.write_text(json.dumps(clocks[0]) + "\n")
    missing = VISUALIZER._load_episodes(agent)
    assert missing[1]["world_time"] is None
    assert missing[1]["recorded_at"] is None


def test_watch_cache_refreshes_when_only_measured_usage_changes(tmp_path):
    for state in ("live", "done"):
        trial = tmp_path / state
        trial.mkdir()
        if state == "done":
            (trial / "result.json").write_text("{}")
        cache = {}
        VISUALIZER._parse_trial_cached(trial, cache)
        ledger = measured_usage(state)
        for count in (123, 4567):
            (trial / "model-usage.json").write_text(
                json.dumps({**ledger, "output_tokens": count})
            )
            assert (
                VISUALIZER._parse_trial_cached(trial, cache)["n_output_tokens"] == count
            )


def test_usage_uses_logical_identity_inside_named_experiment(tmp_path):
    trial = tmp_path / "experiment" / "task" / "codex"
    trial.mkdir(parents=True)
    (trial / "config.json").write_text(json.dumps({"trial_name": "preview-owned"}))
    (trial / "development.json").write_text(json.dumps({"preview_id": "preview-owned"}))
    (trial / "model-usage.json").write_text(json.dumps(measured_usage("preview-owned")))
    usage, source = VISUALIZER._trial_usage({"trial_name": "preview-owned"}, trial)
    assert source == "litellm_dump" and usage["output"] == 19124
    moved = tmp_path / "preview" / "preview-owned"
    moved.parent.mkdir()
    trial.rename(moved)
    assert VISUALIZER._trial_usage({"trial_name": "preview-owned"}, moved)[0] == usage
    (moved / "config.json").write_text(json.dumps({"trial_name": "preview-foreign"}))
    usage, source = VISUALIZER._trial_usage({"trial_name": "preview-owned"}, moved)
    assert source == "invalid_model_usage" and usage["output"] is None


def test_explicit_disabled_recording_is_visible_without_video(tmp_path):
    (tmp_path / 'config.json').write_text(json.dumps({
        'environment': {'kwargs': {
            'desktop_recording': {'enabled': False},
            'desktop_recording_source': 'trial',
        }},
    }))
    assert VISUALIZER._load_desktop_recording(tmp_path) == {
        'status': 'disabled', 'source': 'trial',
    }
    (tmp_path / 'config.json').write_text(json.dumps({
        'environment': {'kwargs': {'desktop_recording': {'enabled': True}}},
    }))
    assert VISUALIZER._load_desktop_recording(tmp_path) is None


def test_budget_ending_is_exposed_for_the_outcome_label(tmp_path):
    """R191: detail page said 执行失败 for world deadlines the board showed as an ending."""
    trial = tmp_path / "preview-deadline"
    (trial / "agent").mkdir(parents=True)
    base = {"started_at": "2026-09-10T01:00:00Z", "finished_at": "2026-09-10T01:05:00Z",
            "status": "AGENT_FAILED"}
    deadline = {"status": "AGENT_FAILED", "code": "world_deadline", "owner": "agent",
                "phase": "agent_execution"}
    stuck = {"status": "AGENT_FAILED", "code": "agent_stuck", "owner": "agent",
             "phase": "agent_execution"}
    for failures, reasons in [([deadline], ["world_deadline"]), ([stuck], []),
                              ([{**deadline, "code": "agent_timeout"}], ["agent_timeout"])]:
        (trial / "result.json").write_text(json.dumps({**base, "failures": failures}))
        assert VISUALIZER.parse_trial(trial)["termination_reasons"] == reasons


def test_outcome_label_names_budget_endings_not_execution_failure():
    source = SCRIPT.read_text()
    assert "world_deadline:'达到世界截止时间'" in source
    assert "if(ending)return ending+' · 已评分';" in source
    for call in ("scorecardStatusLabel(T.scorecard_status,T.termination_reasons)",
                 "scorecardStatusLabel(status,T.termination_reasons)"):
        assert call in source
