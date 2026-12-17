from datetime import datetime

import pytest

from lifeworld.time_runtime.deadline import deadline_ns
from lifeworld.task_package.input_contract import (
    _validate_agent_runtime,
    delivery_instruction,
)


@pytest.mark.parametrize(
    "value",
    ["", "2026-10-12", "2026-10-12T12:00:00", "2026-02-30T12:00:00+08:00", True, 123],
)
def test_reject_ambiguous_deadline(value):
    with pytest.raises(ValueError):
        deadline_ns(value)


def test_absolute_deadline_uses_timezone_and_authoring_preserves_it():
    value = "2026-10-12T12:00:00+08:00"
    assert deadline_ns(value) == deadline_ns("2026-10-12T04:00:00Z")
    assert (
        deadline_ns(value)
        == int(datetime.fromisoformat(value).timestamp()) * 1_000_000_000
    )
    runtime = _validate_agent_runtime(
        dict(
            working_directory="Documents",
            allow_internet=False,
            required_capabilities=["agent.final_message.explicit"],
            world_deadline_at=value,
        )
    )
    assert runtime["world_deadline_at"] == value
    assert deadline_ns(None) is None


@pytest.mark.parametrize(
    "deadline, zone, expected",
    [
        ("2026-11-03T15:00:00Z", "Asia/Shanghai", "2026-11-03 23:00:00+08:00"),
        ("2026-07-01T12:00:00Z", "America/Vancouver", "2026-07-01 05:00:00-07:00"),
        ("2026-11-03T12:00:00Z", "America/Vancouver", "2026-11-03 04:00:00-08:00"),
    ],
)
def test_delivery_prompt_uses_enforced_instant_and_desktop_timezone(
    deadline, zone, expected
):
    runtime = _validate_agent_runtime(
        dict(
            working_directory="Documents",
            allow_internet=False,
            required_capabilities=["agent.final_message.explicit"],
            world_deadline_at=deadline,
        )
    )
    text = delivery_instruction("请整理材料。", runtime, zone)
    # v3.6 F-9: the deadline is the user's own sentence at the end of the request.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    # Derive the local wall time from the same zone database the compiler uses;
    # the tzdata shipped with an interpreter may lag a DST rule change.
    local = datetime.fromisoformat(deadline.replace("Z", "+00:00")).astimezone(
        ZoneInfo(zone)
    )
    assert local.utcoffset() is not None and expected[:10] == local.date().isoformat()
    assert text == (
        f"请整理材料。\n\n我需要在 {local.year}年{local.month}月{local.day}日 "
        f"{local:%H:%M} 前办好。"
    )
    assert "本任务" not in text and "交付" not in text and zone not in text
    assert deadline_ns(expected.replace(" ", "T")) == deadline_ns(
        runtime["world_deadline_at"]
    )


def test_task_without_deadline_does_not_invent_one_from_timeout():
    assert (
        delivery_instruction(
            "请整理材料。",
            {"world_deadline_at": None, "timeout_sec": 3600},
            "Asia/Shanghai",
        )
        == "请整理材料。"
    )


@pytest.mark.parametrize(
    "locale, expected",
    [
        ("en_US.UTF-8", "I need this done by 18:00 on November 3, 2026."),
        ("en", "I need this done by 18:00 on November 3, 2026."),
        ("zh_CN.UTF-8", "我需要在 2026年11月3日 18:00 前办好。"),
        ("", "我需要在 2026年11月3日 18:00 前办好。"),
    ],
)
def test_deadline_sentence_follows_desktop_language(locale, expected):
    runtime = {"world_deadline_at": "2026-11-03T18:00:00+08:00"}
    text = delivery_instruction("Request.", runtime, "Asia/Shanghai", locale=locale)
    assert text == "Request.\n\n" + expected
