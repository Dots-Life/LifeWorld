"""The additional everyday app must own durable, private business records."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

PATH = Path(__file__).resolve().parents[1] / "packages/app/living-notes/1.0.0/src/living_notes/app.py"
spec = spec_from_file_location("personal_notes_test_subject", PATH)
module = module_from_spec(spec)
spec.loader.exec_module(module)


def app():
    value = module.Application(SimpleNamespace(clock=SimpleNamespace(iso=lambda:"2026-09-22T18:00:00+08:00")))
    value.set_user("wang_ning")
    return value


def test_notes_keep_revision_history_and_ownership_after_snapshot_restore():
    original = app()
    note = original.create("访谈备忘", "先问实际经历。", "work", "create-1")
    updated = original.update(note["note_id"], 1, "访谈备忘", "确认有没有理解错。", "work", "update-1")
    assert updated["revision"] == 2
    assert original.update(note["note_id"], 1, "旧标题", "旧内容", "life", "stale")["error"]
    restored = app()
    restored.restore(original.snapshot())
    assert restored.home()["notes"] == [updated]
    assert [n["body"] for n in restored.history(note["note_id"])["versions"]] == ["确认有没有理解错。", "先问实际经历。"]
    restored.set_user("chen_ke")
    assert restored.home()["notes"] == []
    assert restored.history(note["note_id"])["error"]
    assert restored.update(note["note_id"], 2, "偷改", "", "life", "forbidden")["error"]


def test_retry_does_not_duplicate_and_archive_is_recoverable():
    value = app()
    note = value.create("购物清单", "洗衣液", "life", "create")
    assert value.create("购物清单", "洗衣液", "life", "create") == note
    assert value.create("别的内容", "", "work", "create")["error"]
    assert len(value.home()["notes"]) == 1
    archived = value.archive(note["note_id"], 1, "archive")
    assert archived["status"] == "archived"
    assert value.home()["notes"] == []
    assert value.update(note["note_id"], 2, "标题", "", "life", "while-archived")["error"]
    restored = app()
    restored.restore(value.snapshot())
    assert restored.archive(note["note_id"], 1, "archive") == archived
    assert restored.restore_note(note["note_id"], 2, "recover")["status"] == "active"
    assert len(restored.home()["notes"]) == 1
    assert len(restored.history(note["note_id"])["versions"]) == 3


def test_blank_title_rejection_does_not_create_or_consume_request_key():
    value = app()
    assert value.create("  ", "", "life", "key")["error"]
    assert value.home()["notes"] == []
    assert not value.create("有效标题", "", "life", "key")["error"]
