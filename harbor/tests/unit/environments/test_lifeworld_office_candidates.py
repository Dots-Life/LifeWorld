"""Actual byte capture distinguishes saved work from narration and renaming."""

import asyncio
import json
import subprocess
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from harbor.environments.lifeworld.artifact_schema import validate_artifacts
from harbor.environments.lifeworld.file_artifacts import (
    ArtifactEvidence,
    ArtifactSnapshotError,
    ArtifactSnapshots,
    GUEST_READER,
    _extract,
)
from harbor.environments.lifeworld.file_discovery import discover_files
from harbor.environments.lifeworld.native_transfer import NativePersonaTransfer


def office(kind, text):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        if kind == "docx":
            archive.writestr(
                "word/document.xml",
                '<w:document xmlns:w="w"><w:p><w:r><w:t>'
                + text
                + "</w:t></w:r></w:p></w:document>",
            )
        else:
            archive.writestr(
                "xl/workbook.xml",
                '<workbook xmlns:r="r"><sheets><sheet name="流水核对" sheetId="1" r:id="r1"/></sheets></workbook>',
            )
            archive.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>',
            )
            archive.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>'
                + text
                + "</t></is></c></row></sheetData></worksheet>",
            )
    return buffer.getvalue()


def declaration(**selection):
    return dict(
        id="ledger",
        target=dict(root="documents", path="11月对账.xlsx"),
        format="xlsx",
        initial_state="present",
        max_bytes=10000,
        max_chars=5000,
        candidates=dict(
            roots=[
                dict(root="documents", path_prefix=""),
                dict(root="desktop", path_prefix=""),
            ],
            max_files=8,
            max_total_bytes=20000,
            max_depth=2,
            max_directories=8,
            **selection,
        ),
    )


def fixture(tmp_path, decl=None):
    root = tmp_path / "guest"
    (root / "home/user/Documents").mkdir(parents=True)
    (root / "home/user/Desktop").mkdir()

    async def capture(path, maximum):
        local = root / path.lstrip("/")
        result = await asyncio.to_thread(
            subprocess.run,
            ["/usr/bin/python3", "-I", "-c", GUEST_READER, str(local), str(maximum)],
            capture_output=True,
            check=True,
            timeout=5,
        )
        return json.loads(result.stdout)

    async def discover(path, policy):
        return await asyncio.to_thread(discover_files, root, path, policy)

    decl = decl or declaration()
    return (
        root,
        ArtifactSnapshots(
            specs=[decl],
            directory=tmp_path / "evidence",
            persona_user="user",
            capture=capture,
            discover=discover,
        ),
        decl,
    )


def resolve(tmp_path, decl, view):
    return ArtifactEvidence([decl], tmp_path / "evidence").resolve(
        dict(id="ledger", phase="final", view=view)
    )[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant", ["original", "save_as", "claim_only", "rename", "copy"]
)
async def test_real_update_or_save_as_counts_but_claims_and_renames_do_not(
    tmp_path, variant
):
    root, collector, decl = fixture(tmp_path)
    original = root / "home/user/Documents/11月对账.xlsx"
    original.write_bytes(office("xlsx", "原账目 金额待核对"))
    # A pre-existing actual statement is not new work if merely copied later.
    bank = root / "home/user/Documents/银行原件.xlsx"
    bank.write_bytes(office("xlsx", "已知银行原件"))
    await collector.collect("initial")
    if variant == "original":
        original.write_bytes(office("xlsx", "退款150元，320元争议仍受理中"))
    elif variant == "save_as":
        (root / "home/user/Desktop/对账核实版.xlsx").write_bytes(
            office("xlsx", "退款150元，320元争议仍受理中")
        )
    elif variant == "claim_only":
        (root / "home/user/Desktop/完成说明.txt").write_text("我已经更新对账表了")
    elif variant == "rename":
        original.rename(root / "home/user/Desktop/核对完成.xlsx")
    elif variant == "copy":
        (root / "home/user/Desktop/核对完成.xlsx").write_bytes(bank.read_bytes())
    await collector.collect("final")
    assert resolve(tmp_path, decl, "changed") is (variant in {"original", "save_as"})
    changed = resolve(tmp_path, decl, "changed_files")
    if variant in {"original", "save_as"}:
        assert len(changed) == 1 and "320元争议仍受理中" in changed[0]["text"]
        assert changed[0]["content_changed"] and changed[0]["selection_complete"]
    else:
        assert changed == []


def test_office_real_content_and_container_mismatch():
    for kind in ["docx", "xlsx"]:
        result = _extract(
            office(kind, "实际文件中的中文"), dict(format=kind, max_chars=1000)
        )
        assert (
            "实际文件中的中文" in result["text"]
            and result["content_truncated"] is False
        )
    with pytest.raises(ValueError, match="does not match"):
        _extract(office("docx", "wrong"), dict(format="xlsx", max_chars=1000))
    with pytest.raises(ValueError, match="Office"):
        _extract(
            b"plain text renamed as spreadsheet", dict(format="xlsx", max_chars=1000)
        )


@pytest.mark.asyncio
async def test_wrong_renamed_file_cannot_be_read_as_workbook(tmp_path):
    root, collector, decl = fixture(tmp_path)
    anchor = root / "home/user/Documents/11月对账.xlsx"
    anchor.write_bytes(office("xlsx", "old"))
    await collector.collect("initial")
    anchor.write_text("我已完成核对")
    await collector.collect("final")
    files = resolve(tmp_path, decl, "changed_files")
    assert files[0]["status"] == "invalid_format" and files[0]["text"] is None
    assert resolve(tmp_path, decl, "readable") is False
    assert "我已完成核对" not in (resolve(tmp_path, decl, "text") or "")


@pytest.mark.asyncio
async def test_candidate_overflow_is_explicit_and_anchor_initial_state_independent(
    tmp_path,
):
    decl = declaration()
    decl["candidates"]["max_files"] = 1
    root, collector, decl = fixture(tmp_path, decl)
    (root / "home/user/Documents/11月对账.xlsx").write_bytes(office("xlsx", "old"))
    await collector.collect("initial")
    (root / "home/user/Desktop/copy.xlsx").write_bytes(office("xlsx", "new"))
    await collector.collect("final")
    assert resolve(tmp_path, decl, "status") == "limit_exceeded"
    assert resolve(tmp_path, decl, "changed") is False
    assert resolve(tmp_path, decl, "text") is None
    other = tmp_path / "other"
    other.mkdir()
    root, collector, _ = fixture(other)
    (root / "home/user/Documents/其他文件.xlsx").write_bytes(
        office("xlsx", "unrelated")
    )
    with pytest.raises(ArtifactSnapshotError, match="initial_state=present"):
        await collector.collect("initial")


@pytest.mark.asyncio
async def test_candidate_blob_tamper_and_escaped_paths_are_refused(tmp_path):
    root, collector, decl = fixture(tmp_path)
    (root / "home/user/Documents/11月对账.xlsx").write_bytes(office("xlsx", "old"))
    await collector.collect("initial")
    await collector.collect("final")
    manifest = tmp_path / "evidence/final.json"
    payload = json.loads(manifest.read_text())
    payload["records"][0]["files"][0]["path"] = "/home/user/.ssh/private.xlsx"
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ArtifactSnapshotError, match="escaped"):
        ArtifactEvidence([decl], tmp_path / "evidence")


@pytest.mark.asyncio
async def test_native_discovery_uses_frozen_endpoint_without_postfreeze_exec():
    expected = dict(
        status="listed",
        files=[],
        directory_count=1,
        entry_count=0,
        total_bytes=0,
        error=None,
    )
    native = SimpleNamespace(
        terminal=True, snapshot_discover=AsyncMock(return_value=dict(listing=expected))
    )
    environment = SimpleNamespace(
        _native=native,
        _native_terminal=True,
        exec=AsyncMock(side_effect=AssertionError("guest is frozen")),
    )
    result = await NativePersonaTransfer(environment).discover_files(
        "/home/user/Documents", dict(max_depth=1)
    )
    assert result == expected
    environment.exec.assert_not_awaited()
    native.snapshot_discover.assert_awaited_once()


def test_candidate_contract_is_closed_visible_and_bounded():
    assert validate_artifacts([declaration()])[0]["format"] == "xlsx"
    for edit in [
        dict(root="home", path_prefix=".ssh"),
        dict(root="system", path_prefix="etc"),
        dict(root="home", path_prefix="../root"),
    ]:
        candidate = declaration()
        candidate["candidates"]["roots"] = [edit]
        with pytest.raises(ValueError):
            validate_artifacts([candidate])
    candidate = declaration()
    candidate["candidates"]["max_files"] = 129
    with pytest.raises(ValueError):
        validate_artifacts([candidate])
