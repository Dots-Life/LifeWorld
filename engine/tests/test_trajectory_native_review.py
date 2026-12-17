"""Conversation journal parsing used by the trial page."""

import json

from tests.test_visualize_lifeworld_runs import VISUALIZER


def test_conversation_journal_preserves_unicode_record_content(tmp_path):
    path = tmp_path / "user-simulator.jsonl"
    row = {"message": "before\u0085middle\u2028next\u2029after"}
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n{", encoding="utf-8")
    assert list(VISUALIZER._conversation_journal_rows(path)) == [row]

