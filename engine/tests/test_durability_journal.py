from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import shutil

import pytest

import lifeworld.core.durability as durability
from lifeworld.core.durability import (
    DurabilityAccessError,
    DurabilityFormatError,
    GENESIS_DIGEST,
    WorldDurabilityJournal,
)
from lifeworld.core.world import World
from lifeworld.kernel.commands import CommandEnvelope, CommandPlan


def _cut(correlation_id: str, *, world_sec: int = 0) -> dict:
    world = World(seed=502)
    world.settle_until(world_sec)
    return {
        "kind": "world_state_cut",
        "correlation_id": correlation_id,
        "world_sec": world_sec,
        "payload": world.persistence_cut(-1),
    }


def _journal_files(root: Path) -> list[Path]:
    return sorted((root / "journal").iterdir())


def test_current_journal_reopens_hash_chained_tail_and_checkpoint(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={"owner": {"value": 0}},
        initial_world_sec=3,
    )
    first = store.append(**_cut("commit-0", world_sec=4))
    second = store.append(**_cut("commit-1", world_sec=7))
    assert first.sequence == 0
    assert first.previous_digest == GENESIS_DIGEST
    assert second.sequence == 1
    assert second.previous_digest == first.record_sha256
    assert first.transaction_id == "transaction-00000000000000000000"
    assert second.transaction_id == "transaction-00000000000000000001"
    assert first.correlation_id == "commit-0"
    assert second.correlation_id == "commit-1"
    assert store.head_world_sec == 7
    store.close()

    reopened = WorldDurabilityJournal.open(root)
    recovery = reopened.recovery()
    assert recovery.checkpoint.state == {"owner": {"value": 0}}
    assert recovery.checkpoint.journal_world_sec == 3
    assert [row.correlation_id for row in recovery.tail] == [
        "commit-0",
        "commit-1",
    ]
    assert recovery.head_sequence == 1
    assert recovery.head_digest == second.record_sha256
    assert recovery.head_world_sec == 7

    checkpoint = reopened.write_checkpoint({"owner": {"value": 2}})
    assert checkpoint.journal_sequence == 1
    assert checkpoint.journal_digest == second.record_sha256
    assert checkpoint.journal_world_sec == 7
    assert reopened.recovery().tail == ()
    assert _journal_files(root) == []
    reopened.close()

    final = WorldDurabilityJournal.open(root)
    assert final.recovery().checkpoint.state == {"owner": {"value": 2}}
    assert final.recovery().tail == ()
    final.close()


def test_checkpoint_rotation_rejects_changed_bytes_under_healthy_writer(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root, initial_state={"value": 0}, initial_world_sec=0
    )
    store.append(**_cut("commit-0"))
    path = next((root / "journal").glob("*.open"))
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b"commit-0", b"commit-x", 1))
    with pytest.raises(DurabilityFormatError, match="changed under the writer"):
        store.write_checkpoint({"value": 1})
    with pytest.raises(DurabilityAccessError, match="faulted"):
        store.append(**_cut("commit-1"))
    store.close()


def test_fsynced_complete_cut_recovers_without_reexecuting_commands(tmp_path):
    root = tmp_path / "durability"
    source = World(seed=502)
    source.kernel.registry.register_command(
        "test.set_value",
        lambda command: CommandPlan(
            {"value": command.payload["value"]},
            changed_refs=("test-owner:one",),
        ),
        producer_system="test_owner",
    )
    baseline = deepcopy(source.snapshot())
    store = WorldDurabilityJournal.create(
        root,
        initial_state=baseline,
        initial_world_sec=source.clock.seconds(),
    )
    result = source.kernel.execute_batch(
        (
            CommandEnvelope(
                "test.set_value",
                {"value": 9},
                aggregate_ref="test-owner:one",
                command_id="commit-after-fsync",
            ),
        ),
        request_id="commit-after-fsync",
    )
    assert result.ok
    committed = source.kernel.event_store.commits()[-1]
    store.append(
        kind="world_state_cut",
        correlation_id="commit-after-fsync",
        world_sec=0,
        payload=source.persistence_cut(-1),
    )
    # Simulate process loss after journal fsync but before any journal-derived
    # in-memory indexes are published by discarding both live objects.
    store.close()

    reopened = WorldDurabilityJournal.open(root)
    recovery = reopened.recovery()
    restored = World(seed=502)
    restored.kernel.registry.register_command(
        "test.set_value",
        lambda command: CommandPlan(
            {"value": command.payload["value"]},
            changed_refs=("test-owner:one",),
        ),
        producer_system="test_owner",
    )
    from lifeworld.core.state_cut import assemble_state_cut

    cut = recovery.tail[0].payload
    restored.restore(assemble_state_cut(cut["state"], cut["commits"]))
    assert restored.kernel.event_store.commits() == (committed,)
    assert restored.kernel.unit_of_work.snapshot() == {
        "test-owner:one": 1,
    }
    reopened.close()


@pytest.mark.parametrize("fault", ["missing", "duplicate", "checksum", "truncate"])
def test_journal_corruption_fails_closed(tmp_path, fault):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={"value": 0},
        initial_world_sec=0,
        segment_max_bytes=2048,
        record_max_bytes=2048,
    )
    store.append(**_cut("commit-0"))
    store.append(**_cut("commit-1"))
    store.close()
    files = _journal_files(root)
    assert len(files) == 2
    sealed = next(path for path in files if path.name.endswith(".segment"))

    if fault == "missing":
        sealed.unlink()
    elif fault == "duplicate":
        digest = sealed.name.removesuffix(".segment").rsplit("-", 1)[-1]
        duplicate = sealed.with_name(
            f"00000000000000000002-00000000000000000002-{digest}.segment"
        )
        shutil.copyfile(sealed, duplicate)
    elif fault == "checksum":
        raw = bytearray(sealed.read_bytes())
        raw[10] ^= 1
        sealed.write_bytes(bytes(raw))
    else:
        sealed.write_bytes(sealed.read_bytes()[:-1])

    with pytest.raises(DurabilityFormatError):
        WorldDurabilityJournal.open(
            root,
            segment_max_bytes=2048,
            record_max_bytes=2048,
        )


def test_checkpoint_rejects_noncanonical_duplicate_and_stale_temp_is_removed(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root, initial_state={"value": 0}, initial_world_sec=0
    )
    store.close()
    stale = root / ".checkpoint.abandoned.tmp"
    stale.write_text("partial", encoding="utf-8")
    reopened = WorldDurabilityJournal.open(root)
    assert not stale.exists()
    reopened.close()

    checkpoint = root / "checkpoint.json"
    value = json.loads(checkpoint.read_text(encoding="utf-8"))
    checkpoint.write_text(json.dumps(value, indent=2), encoding="utf-8")
    with pytest.raises(DurabilityFormatError, match="not canonical"):
        WorldDurabilityJournal.open(root)


def test_concurrent_writer_is_rejected(tmp_path):
    root = tmp_path / "durability"
    first = WorldDurabilityJournal.create(root, initial_state={}, initial_world_sec=0)
    with pytest.raises(RuntimeError, match="already has a writer"):
        WorldDurabilityJournal.open(root)
    first.close()


def test_short_os_write_is_completed_before_record_fsync(tmp_path, monkeypatch):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
    )
    original_write = durability.os.write
    write_calls = 0

    def short_write(descriptor, value):
        nonlocal write_calls
        write_calls += 1
        return original_write(descriptor, value[:7])

    monkeypatch.setattr(durability.os, "write", short_write)
    store.append(**_cut("commit-0"))
    store.close()
    assert write_calls > 1
    reopened = WorldDurabilityJournal.open(root)
    assert [row.correlation_id for row in reopened.recovery().tail] == ["commit-0"]
    reopened.close()


def test_transaction_ids_are_global_and_world_time_never_moves_backwards(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={"value": 0},
        initial_world_sec=3,
    )
    first = store.append(**_cut("commit-0", world_sec=5))
    second = store.append(**_cut("commit-1", world_sec=5))
    assert first.transaction_id != second.transaction_id
    with pytest.raises(ValueError, match="cannot move backwards"):
        store.append(**_cut("commit-2", world_sec=4))
    assert store.head_sequence == 1
    checkpoint = store.write_checkpoint({"value": 2})
    assert checkpoint.journal_sequence == 1
    third = store.append(**_cut("commit-2", world_sec=6))
    assert third.transaction_id == "transaction-00000000000000000002"
    store.close()

    reopened = WorldDurabilityJournal.open(root)
    recovery = reopened.recovery()
    assert recovery.checkpoint.journal_sequence == 1
    assert [row.transaction_id for row in recovery.tail] == [third.transaction_id]
    assert recovery.head_world_sec == 6
    reopened.close()


def test_torn_open_tail_discards_only_the_uncommitted_frame(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
    )
    first = store.append(**_cut("commit-0"))
    store.append(**_cut("commit-1"))
    store.close()
    open_path = next(path for path in _journal_files(root) if path.suffix == ".open")
    original = open_path.read_bytes()
    first_frame = b"".join(original.splitlines(keepends=True)[:2])
    open_path.write_bytes(original[:-8])

    reopened = WorldDurabilityJournal.open(root)
    recovery = reopened.recovery()
    assert [row.record_sha256 for row in recovery.tail] == [first.record_sha256]
    assert open_path.read_bytes() == first_frame
    reopened.close()

    final = WorldDurabilityJournal.open(root)
    assert [row.record_sha256 for row in final.recovery().tail] == [first.record_sha256]
    final.close()


def test_store_root_symlink_is_rejected(tmp_path):
    real_root = tmp_path / "real-durability"
    store = WorldDurabilityJournal.create(
        real_root,
        initial_state={},
        initial_world_sec=0,
    )
    store.close()
    linked_root = tmp_path / "linked-durability"
    linked_root.symlink_to(real_root, target_is_directory=True)
    with pytest.raises(DurabilityFormatError, match="not a real directory"):
        WorldDurabilityJournal.open(linked_root)


@pytest.mark.parametrize("entry_kind", ["checkpoint", "journal", "lock", "segment"])
def test_symlinked_store_entries_are_rejected(tmp_path, entry_kind):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
    )
    store.append(**_cut("commit-0"))
    store.close()
    if entry_kind == "journal":
        target = root / "journal"
        outside = tmp_path / "outside-journal"
        target.rename(outside)
        target.symlink_to(outside, target_is_directory=True)
    else:
        targets = {
            "checkpoint": root / "checkpoint.json",
            "lock": root / "writer.lock",
            "segment": _journal_files(root)[0],
        }
        target = targets[entry_kind]
        outside = tmp_path / f"outside-{entry_kind}"
        outside.write_text("external", encoding="utf-8")
        target.unlink()
        target.symlink_to(outside)
    with pytest.raises((DurabilityFormatError, DurabilityAccessError)):
        WorldDurabilityJournal.open(root)


def test_store_path_that_is_a_file_fails_with_owned_format_error(tmp_path):
    root = tmp_path / "durability"
    root.write_text("not-a-directory", encoding="utf-8")
    with pytest.raises(DurabilityFormatError, match="not a real directory"):
        WorldDurabilityJournal.create(
            root,
            initial_state={},
            initial_world_sec=0,
        )
    with pytest.raises(DurabilityFormatError, match="not a real directory"):
        WorldDurabilityJournal.open(root)


def test_permission_failure_is_an_owned_access_error(tmp_path, monkeypatch):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
    )
    store.close()
    original_open = durability.os.open

    def deny_writer_lock(path, *args, **kwargs):
        if Path(path) == root / "writer.lock":
            raise PermissionError("denied by test")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(durability.os, "open", deny_writer_lock)
    with pytest.raises(DurabilityAccessError, match="cannot acquire"):
        WorldDurabilityJournal.open(root)


def test_create_permission_failure_is_an_owned_access_error(tmp_path, monkeypatch):
    root = tmp_path / "durability"
    original_mkdir = Path.mkdir

    def deny_root_creation(path, *args, **kwargs):
        if path == root:
            raise PermissionError("denied by test")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_root_creation)
    with pytest.raises(DurabilityAccessError, match="cannot create"):
        WorldDurabilityJournal.create(
            root,
            initial_state={},
            initial_world_sec=0,
        )


def test_record_checkpoint_and_segment_bounds_survive_reopen(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
        segment_max_bytes=2048,
        record_max_bytes=2048,
        checkpoint_max_bytes=1024,
    )
    oversized = _cut("commit-0")
    oversized["payload"]["state"]["systems"] = {"large": {"blob": "x" * 20000}}
    with pytest.raises(ValueError, match="record exceeds"):
        store.append(**oversized)
    assert store.head_sequence == -1
    store.append(**_cut("commit-0"))
    assert all(path.lstat().st_size <= 2048 for path in _journal_files(root))
    with pytest.raises(ValueError, match="checkpoint exceeds"):
        store.write_checkpoint({"blob": "x" * 2000})
    store.close()

    reopened = WorldDurabilityJournal.open(
        root,
        segment_max_bytes=2048,
        record_max_bytes=2048,
        checkpoint_max_bytes=1024,
    )
    recovery = reopened.recovery()
    assert recovery.checkpoint.state == {}
    assert [row.correlation_id for row in recovery.tail] == ["commit-0"]
    reopened.write_checkpoint({"value": 1})
    assert _journal_files(root) == []
    reopened.close()


def test_partial_append_faults_writer_until_reopen_repairs_tail(tmp_path, monkeypatch):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
    )
    original_write = durability.os.write
    write_calls = 0

    def fail_after_partial_write(descriptor, value):
        nonlocal write_calls
        write_calls += 1
        if write_calls == 1:
            return original_write(descriptor, value[:7])
        raise OSError("injected append failure")

    monkeypatch.setattr(durability.os, "write", fail_after_partial_write)
    with pytest.raises(DurabilityAccessError, match="requires recovery"):
        store.append(**_cut("commit-0"))
    with pytest.raises(DurabilityAccessError, match="faulted"):
        store.append(**_cut("commit-0"))
    monkeypatch.setattr(durability.os, "write", original_write)
    store.close()

    reopened = WorldDurabilityJournal.open(root)
    assert reopened.recovery().tail == ()
    record = reopened.append(**_cut("commit-0"))
    assert record.sequence == 0
    reopened.close()


def test_complete_but_invalid_commit_marker_fails_closed(tmp_path):
    root = tmp_path / "durability"
    store = WorldDurabilityJournal.create(
        root,
        initial_state={},
        initial_world_sec=0,
    )
    store.append(**_cut("commit-0"))
    store.close()
    open_path = _journal_files(root)[0]
    lines = open_path.read_bytes().splitlines(keepends=True)
    marker = json.loads(lines[1])
    marker["record_sha256"] = "0" * 64
    lines[1] = (
        json.dumps(marker, sort_keys=True, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    open_path.write_bytes(b"".join(lines))
    with pytest.raises(DurabilityFormatError, match="invalid durability commit marker"):
        WorldDurabilityJournal.open(root)
