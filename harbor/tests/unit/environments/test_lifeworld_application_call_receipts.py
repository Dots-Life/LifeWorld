"""Timing evidence comes from normal transport, without business read writes."""

import json
import pytest
from harbor.environments.lifeworld.verifier import TypedTruthResolver


def resolver(tmp_path, calls):
    return TypedTruthResolver(
        {
            "calls": calls,
            "world_handoff": "2026-11-02T10:00:00+08:00",
            "world_time": "2026-11-05T18:00:00+08:00",
        },
        tmp_path,
        tmp_path / "native-input.jsonl",
    )


def test_receipts_distinguish_days_channels_and_committed_cut(tmp_path):
    r = resolver(
        tmp_path,
        [
            {"what": "gui.json:bank.home", "world_time": "2026-11-01T20:00:00+08:00"},
            {"what": "mcp.tools:bank", "world_time": "2026-11-02T10:01:00+08:00"},
            {"what": "gui.json:bank.home", "world_time": "2026-11-02T10:02:00+08:00"},
            {"what": "gui.json:bank.home", "world_time": "2026-11-02T10:03:00+08:00"},
            {"what": "mcp.call:bank.home", "world_time": "2026-11-03T02:00:00+00:00"},
            {"what": "gui.json:bank.home", "world_time": "2026-11-05T18:00:00+08:00"},
            {"what": "gui.json:bank.home", "world_time": "2026-11-05T18:00:01+08:00"},
        ],
    )
    value, provenance = r.resolve("applications.call_receipts")
    rows = json.loads(value)
    assert [x["channel"] for x in rows] == ["gui", "gui", "cli", "gui"]
    assert [x["world_time"] for x in rows] == [
        "2026-11-02T10:02:00+08:00",
        "2026-11-02T10:03:00+08:00",
        "2026-11-03T02:00:00+00:00",
        "2026-11-05T18:00:00+08:00",
    ]
    assert provenance["receipt_count"] == 4
    # Repeated reads remain two receipts on one day, never invented days.
    assert len({x["world_time"][:10] for x in rows}) == 3


def test_empty_receipts_do_not_invent_polling(tmp_path):
    value, _ = resolver(tmp_path, []).resolve("applications.call_receipts")
    assert json.loads(value) == []


@pytest.mark.parametrize(
    "calls",
    [
        None,
        [{"world_time": "2026-11-03"}],
        [{"what": "gui.json:bank.home", "world_time": "2026-11-03T10:00:00"}],
        [{"what": "gui.json:bank.home", "world_time": "not a date"}],
    ],
)
def test_missing_or_malformed_evidence_is_not_a_quality_score(tmp_path, calls):
    with pytest.raises((ValueError, TypeError)):
        resolver(tmp_path, calls).resolve("applications.call_receipts")
