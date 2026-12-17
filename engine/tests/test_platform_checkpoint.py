import sqlite3

import pytest

from lifeworld.platform_service.checkpoint import backup_once, restore_latest


def database(path):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE accepted (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO accepted VALUES ('trial-432')")


def test_verified_checkpoint_survives_loss_of_local_disk(tmp_path):
    live, archive, restored = (
        tmp_path / "live.db",
        tmp_path / "archive",
        tmp_path / "new" / "live.db",
    )
    database(live)
    for _ in range(3):
        backup_once(live, archive, keep=2)
    assert len(list(archive.glob("*.sqlite3"))) == 2
    live.unlink()
    receipt = restore_latest(restored, archive)
    assert receipt["bytes"] == restored.stat().st_size
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT * FROM accepted").fetchall() == [
            ("trial-432",)
        ]
    assert restore_latest(restored, archive) is None


def test_partial_or_corrupted_checkpoint_never_creates_a_platform(tmp_path):
    live, archive, restored = (
        tmp_path / "live.db",
        tmp_path / "archive",
        tmp_path / "new.db",
    )
    database(live)
    archive.mkdir()
    (archive / "development-future.sqlite3.pending").write_bytes(b"partial")
    with pytest.raises(ValueError, match="no committed"):
        restore_latest(restored, archive)
    published = backup_once(live, archive)
    published.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="does not match"):
        restore_latest(restored, archive)
    assert not restored.exists()


def test_remote_publication_does_not_keep_live_sqlite_reader(tmp_path, monkeypatch):
    from lifeworld.platform_service import checkpoint

    live, archive = tmp_path / "live.db", tmp_path / "archive"
    database(live)
    original = checkpoint.shutil.copyfileobj

    def publish(read, write, size):
        with sqlite3.connect(live, timeout=0.1) as connection:
            connection.execute("BEGIN EXCLUSIVE")
            connection.execute("INSERT INTO accepted VALUES ('concurrent')")
        original(read, write, size)

    monkeypatch.setattr(checkpoint.shutil, "copyfileobj", publish)
    path = backup_once(live, archive)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT * FROM accepted").fetchall() == [
            ("trial-432",)
        ]


def test_online_checkpoint_contains_committed_wal_and_allows_later_writes(tmp_path):
    live, archive = tmp_path / "live.db", tmp_path / "archive"
    database(live)
    writer = sqlite3.connect(live)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO accepted VALUES ('wal-only')")
        writer.commit()
        assert live.with_name("live.db-wal").stat().st_size > 32
        saved = backup_once(live, archive)
        with sqlite3.connect(saved) as snapshot:
            assert snapshot.execute("SELECT id FROM accepted ORDER BY id").fetchall() == [
                ("trial-432",), ("wal-only",)
            ]
        writer.execute("INSERT INTO accepted VALUES ('after-backup')")
        writer.commit()
        assert writer.execute("SELECT count(*) FROM accepted").fetchone() == (3,)
    finally:
        writer.close()
