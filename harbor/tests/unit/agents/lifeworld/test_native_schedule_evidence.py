"""Schedule diagnostics use native identities and machine-readable expressions."""

from datetime import datetime
import json
from zoneinfo import ZoneInfo

from claude_agent_sdk import (
    AssistantMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from harbor_cua.native_schedule_audit import NativeScheduleAudit


def test_recurring_cron_acknowledgement_uses_correlated_request(tmp_path):
    audit = NativeScheduleAudit(tmp_path / "audit", "session", timezone="Asia/Shanghai")
    created = int(
        datetime(2026, 10, 19, 9, 28, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1e9
    )
    audit.observe(
        AssistantMessage(
            content=[
                ToolUseBlock("one", "CronCreate", {"cron": "27 9 20 10 *"}),
                ToolUseBlock("daily", "CronCreate", {"cron": "47 9 * * *"}),
            ],
            model="fixture",
        ),
        world_time_ns=created,
    )
    # The two tool results arrive in reverse order. Matching by tool identity
    # matters: the English display string contains no five-field expression.
    audit.observe(
        UserMessage(
            content=[ToolResultBlock("daily", "Scheduled")],
            tool_use_result={
                "id": "6e3311c0",
                "humanSchedule": "Every day at 9:47 AM",
                "recurring": True,
                "durable": True,
            },
        ),
        world_time_ns=created,
    )
    rows = [json.loads(line) for line in audit.path.read_text().splitlines()]
    receipt = rows[-1]
    assert receipt["cron"] == "47 9 * * *"
    assert receipt["cron_source"] == "tool_request"
    assert receipt["next_due_world_wall_ns"] == int(
        datetime(2026, 10, 19, 9, 47, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
        * 1e9
    )
    assert "one" in audit.requests

    audit.observe(
        AssistantMessage(
            content=[ToolUseBlock("list", "CronList", {})], model="fixture"
        )
    )
    audit.observe(
        UserMessage(
            content=[ToolResultBlock("list", "Jobs")],
            tool_use_result={
                "jobs": [
                    {
                        "id": "6e3311c0",
                        "cron": "47 9 * * *",
                        "humanSchedule": "Every day at 9:47 AM",
                        "recurring": True,
                    }
                ]
            },
        ),
        world_time_ns=created,
    )
    last = json.loads(audit.path.read_text().splitlines()[-1])
    assert (
        last["jobs"][0]["next_due_world_wall_ns"] == receipt["next_due_world_wall_ns"]
    )


def test_application_result_id_is_not_a_native_schedule_deletion(tmp_path):
    audit = NativeScheduleAudit(tmp_path / "audit", "session")
    audit.observe(UserMessage(content=[], tool_use_result={"id": "application-4"}))
    assert not audit.path.exists()
