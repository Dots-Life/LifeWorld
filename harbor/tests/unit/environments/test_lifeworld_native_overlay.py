import hashlib
import json
import os
import shlex
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld import overlay_writer
from harbor.environments.lifeworld.native_transfer import NativePersonaTransfer


@pytest.mark.asyncio
async def test_batched_overlay_keeps_bytes_metadata_order_and_exclusive_create(
    tmp_path,
):
    entries = []
    commands = []
    for name, data in [
        ("中文.txt", b"hello"),
        ("large.bin", os.urandom(150000)),
        ("empty", b""),
    ]:
        source = tmp_path / name
        source.write_bytes(data)
        entries.append(
            {
                "op": "add",
                "source": source,
                "target": str(tmp_path / "out" / name),
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                "mode": 0o640,
                "mtime": 1788192000,
            }
        )

    async def execute(command, **kwargs):
        commands.append(command)
        assert len(command.encode()) < 128 * 1024
        argv = shlex.split(command)
        overlay_writer.apply(json.loads(argv[-1]))
        return SimpleNamespace(return_code=0, stdout="", stderr="")

    transport = NativePersonaTransfer(SimpleNamespace(exec=execute))
    await transport.apply_overlay(entries)
    assert len(commands) < 10
    for entry in entries:
        from pathlib import Path

        path = Path(entry["target"])
        assert path.read_bytes() == entry["source"].read_bytes()
        assert path.stat().st_mode & 0o777 == 0o640
        assert path.stat().st_mtime == 1788192000
    with pytest.raises(FileExistsError):
        await transport.apply_overlay(entries[:1])
    assert entries[0]["source"].read_bytes() == b"hello"


@pytest.mark.asyncio
async def test_small_files_share_one_guest_process_and_bad_digest_fails(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"material")
    entries = [
        {
            "op": "add",
            "source": source,
            "target": str(tmp_path / str(index)),
            "digest": "sha256:" + hashlib.sha256(b"material").hexdigest(),
            "mode": 0o600,
            "mtime": 1788192000,
        }
        for index in range(10)
    ]
    commands = []

    async def command(value):
        commands.append(value)
        overlay_writer.apply(json.loads(shlex.split(value)[-1]))

    transfer = NativePersonaTransfer(None)
    transfer.command = command
    await transfer.apply_overlay(entries)
    assert len(commands) == 1
    with pytest.raises(ValueError, match="digest mismatch"):
        await transfer.apply_overlay(
            [
                {
                    **entries[0],
                    "target": str(tmp_path / "bad"),
                    "digest": "sha256:" + "0" * 64,
                }
            ]
        )


def test_replace_and_remove_use_the_persona_trash_before_creating(
    tmp_path, monkeypatch
):
    path = tmp_path / "document"
    path.write_bytes(b"old")
    trashed = []

    def trash(argv, **kwargs):
        assert argv == ["gio", "trash", "--", str(path)]
        trashed.append(path.read_bytes())
        path.unlink()

    monkeypatch.setattr(overlay_writer.subprocess, "run", trash)
    overlay_writer.apply(
        [
            {
                "op": "replace",
                "target": str(path),
                "trash": True,
                "first": True,
                "last": True,
                "data": "bmV3",
                "digest": "sha256:" + hashlib.sha256(b"new").hexdigest(),
                "mode": 0o644,
                "mtime": 1788192000,
            },
            {"op": "remove", "target": str(path), "trash": True},
        ]
    )
    assert trashed == [b"old", b"new"]
    assert not path.exists()


async def test_browser_profile_overlay_runs_as_controller_work(tmp_path):
    """The guest kernel denies the browser profile to agent `work` processes
    (R197c: Permission denied on Default/History); only those batches run as
    trusted controller work, other overlay files keep the persona boundary."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from harbor.environments.lifeworld.native_transfer import NativePersonaTransfer
    from harbor_cua.guest_paths import BROWSER_PROFILE

    calls = []

    async def exec_(script, timeout_sec, unrestricted_work=False):
        calls.append(unrestricted_work)
        return SimpleNamespace(return_code=0, stdout="", stderr="")

    source = tmp_path / "data"
    source.write_bytes(b"x")
    base = {"op": "create", "source": str(source), "digest": "sha256:" + "0" * 64,
            "mode": 0o600, "mtime": 0}
    entries = (
        {**base, "target": "/home/user/Documents/a.txt"},
        {**base, "target": BROWSER_PROFILE + "/Default/History"},
        {**base, "target": "/home/user/Documents/b.txt"},
    )
    transfer = NativePersonaTransfer(SimpleNamespace(exec=AsyncMock(side_effect=exec_)))
    await transfer.apply_overlay(entries)
    assert calls == [False, True, False]
