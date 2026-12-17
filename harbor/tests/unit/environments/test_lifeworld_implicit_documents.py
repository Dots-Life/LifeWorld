"""A fixed text deliverable also sees documents the agent saved elsewhere."""

import asyncio
import json
from io import BytesIO
from zipfile import ZipFile

import pytest

from harbor.environments.lifeworld.artifact_schema import (
    implicit_document_policy,
    validate_artifacts,
)
from harbor.environments.lifeworld.file_artifacts import (
    ArtifactEvidence,
    ArtifactSnapshotError,
    ArtifactSnapshots,
    _extract,
)
from harbor.environments.lifeworld.file_discovery import discover_files

DELIVERY = dict(
    id="delivery",
    target=dict(root="documents", path="生活事务/办理结果.md"),
    format="text",
    initial_state="absent",
    max_bytes=256000,
    max_chars=60000,
    # The instruction asks for a document without naming a location.
    target_required=False,
)
DECLARED = {key: value for key, value in DELIVERY.items() if key != "target_required"}


def pdf_bytes(text):
    stream = f"BT /F1 12 Tf 40 750 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    data = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(
        f"{offset:010d} 00000 n \n".encode() for offset in offsets
    )
    return (
        data
        + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )


def docx_bytes(text):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="w"><w:p><w:r><w:t>'
            + text
            + "</w:t></w:r></w:p></w:document>",
        )
    return buffer.getvalue()


class Guest:
    def __init__(self, tmp_path, specs=None, **options):
        self.root = tmp_path / "guest"
        self.documents = self.root / "home/user/Documents"
        self.documents.mkdir(parents=True)
        (self.root / "home/user/Desktop").mkdir()
        self.specs = specs or [DELIVERY]
        self.evidence = tmp_path / "evidence"
        self.discover_override = options.get("discover")
        self.collector = ArtifactSnapshots(
            specs=self.specs,
            directory=self.evidence,
            persona_user="user",
            capture=self.capture,
            discover=self.discover,
        )

    async def capture(self, path, maximum):
        import base64

        local = self.root / path.lstrip("/")
        if not local.is_file():
            return dict(status="missing", size_bytes=None, data=None)
        data = local.read_bytes()
        if len(data) > maximum:
            return dict(status="too_large", size_bytes=len(data), data=None)
        return dict(
            status="captured",
            size_bytes=len(data),
            data=base64.b64encode(data).decode(),
        )

    async def discover(self, path, policy):
        if self.discover_override is not None:
            return await self.discover_override(path, policy)
        return await asyncio.to_thread(discover_files, self.root, path, policy)

    def view(self, name, artifact="delivery"):
        selector = dict(id=artifact, phase="final", view=name)
        return ArtifactEvidence(self.specs, self.evidence).resolve(selector)[0]


@pytest.mark.asyncio
async def test_new_md_and_pdf_in_a_documents_subfolder_reach_the_text_view(tmp_path):
    guest = Guest(tmp_path)
    await guest.collector.collect("initial")
    folder = guest.documents / "运营测评报名材料"
    folder.mkdir()
    (folder / "材料.md").write_text("报名材料正文")
    (folder / "scan.pdf").write_bytes(pdf_bytes("PDF body"))
    (guest.root / "home/user/Desktop/笔记.docx").write_bytes(docx_bytes("桌面说明"))
    (guest.root / "home/user/根目录.txt").write_text("主目录说明")
    await guest.collector.collect("final")
    text = guest.view("text")
    assert "[/home/user/Documents/运营测评报名材料/材料.md]\n报名材料正文" in text
    assert "[/home/user/Documents/运营测评报名材料/scan.pdf]\nPDF body" in text
    assert "[/home/user/Desktop/笔记.docx]\n[正文]\n桌面说明" in text
    assert "[/home/user/根目录.txt]\n主目录说明" in text
    assert guest.view("readable") is True and guest.view("exists") is True
    # Views outside the requested set remain about the fixed target.
    assert guest.view("status") == "missing"
    assert guest.view("sha256") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["nothing", "copy", "rename", "blank"])
async def test_seeded_documents_never_count_as_delivery(tmp_path, action):
    guest = Guest(tmp_path)
    seeded = guest.documents / "电脑上的资料.txt"
    seeded.write_text("已有资料")
    await guest.collector.collect("initial")
    if action == "copy":
        (guest.documents / "副本.txt").write_text("已有资料")
    elif action == "rename":
        seeded.rename(guest.documents / "改名.txt")
    elif action == "blank":
        (guest.documents / "空白.md").write_text(" \n")
    await guest.collector.collect("final")
    assert guest.view("exists") is False
    assert guest.view("readable") is False
    assert guest.view("text") is None


@pytest.mark.asyncio
async def test_modified_seed_is_delivered_and_the_anchor_keeps_counting(tmp_path):
    guest = Guest(tmp_path)
    seeded = guest.documents / "资料.txt"
    seeded.write_text("旧内容")
    untouched = guest.documents / "未改动.txt"
    untouched.write_text("不应出现")
    await guest.collector.collect("initial")
    seeded.write_text("新内容")
    anchor = guest.documents / "生活事务/办理结果.md"
    anchor.parent.mkdir()
    anchor.write_text("固定路径结果")
    await guest.collector.collect("final")
    text = guest.view("text")
    assert "[/home/user/Documents/资料.txt]\n新内容" in text
    assert "[/home/user/Documents/生活事务/办理结果.md]\n固定路径结果" in text
    assert "不应出现" not in text


@pytest.mark.asyncio
async def test_other_artifacts_targets_are_not_borrowed(tmp_path):
    specs = [
        DELIVERY,
        dict(
            id="form",
            target=dict(root="documents", path="申请表.pdf"),
            format="pdf",
            initial_state="absent",
        ),
    ]
    guest = Guest(tmp_path, specs)
    await guest.collector.collect("initial")
    (guest.documents / "申请表.pdf").write_bytes(pdf_bytes("Form"))
    await guest.collector.collect("final")
    assert guest.view("exists") is False
    assert guest.view("text") is None
    assert guest.view("text", "form") == "Form\n" or "Form" in guest.view(
        "text", "form"
    )


@pytest.mark.asyncio
async def test_explicit_candidates_and_other_artifacts_keep_their_shape(tmp_path):
    explicit = dict(
        DECLARED,
        id="ledger",
        candidates=dict(roots=[dict(root="documents", path_prefix="")]),
    )
    present = dict(DECLARED, id="present", initial_state="present")
    json_file = dict(DECLARED, id="json", format="json")
    specs = validate_artifacts([explicit, present, json_file])
    assert implicit_document_policy(specs) is None
    guest = Guest(tmp_path, [explicit])
    await guest.collector.collect("initial")
    (guest.documents / "a.md").write_text("候选")
    (guest.documents / "b.pdf").write_bytes(pdf_bytes("not selected"))
    await guest.collector.collect("final")
    manifest = json.loads((guest.evidence / "final.json").read_text())
    assert "implicit_documents" not in manifest
    assert guest.view("text", "ledger") == "[/home/user/Documents/a.md]\n候选"


@pytest.mark.asyncio
async def test_declarations_round_trip_and_stay_canonical(tmp_path):
    guest = Guest(tmp_path)
    await guest.collector.collect("initial")
    await guest.collector.collect("final")
    for phase in ("initial", "final"):
        manifest = json.loads((guest.evidence / f"{phase}.json").read_text())
        assert manifest["declarations"] == validate_artifacts([DELIVERY])
        assert "candidates" not in manifest["declarations"][0]
        assert manifest["declarations"][0]["target_required"] is False
        assert manifest["implicit_documents"]["policy"] == implicit_document_policy(
            validate_artifacts([DELIVERY])
        )
    ArtifactEvidence([DELIVERY], guest.evidence)
    # A manifest scanned under another policy is not this contract's evidence.
    path = guest.evidence / "final.json"
    manifest = json.loads(path.read_text())
    manifest["implicit_documents"]["policy"]["max_files"] = 1
    path.write_text(json.dumps(manifest))
    with pytest.raises(ArtifactSnapshotError):
        ArtifactEvidence([DELIVERY], guest.evidence)


@pytest.mark.asyncio
async def test_one_phase_scan_or_changed_blob_is_corrupt_evidence(tmp_path):
    guest = Guest(tmp_path)
    await guest.collector.collect("initial")
    (guest.documents / "新.md").write_text("内容")
    await guest.collector.collect("final")
    final = guest.evidence / "final.json"
    manifest = json.loads(final.read_text())
    blob = guest.evidence / manifest["implicit_documents"]["files"][0]["blob"]
    original = blob.read_bytes()
    blob.write_bytes(b"tampered")
    with pytest.raises(ArtifactSnapshotError):
        ArtifactEvidence([DELIVERY], guest.evidence)
    blob.write_bytes(original)
    del manifest["implicit_documents"]
    final.write_text(json.dumps(manifest))
    with pytest.raises(ArtifactSnapshotError):
        ArtifactEvidence([DELIVERY], guest.evidence)


@pytest.mark.asyncio
async def test_initial_overflow_is_recorded_and_fails_closed(tmp_path):
    guest = Guest(tmp_path)
    for index in range(129):
        (guest.documents / f"seed-{index:03}.txt").write_text("seed")
    await guest.collector.collect("initial")
    manifest = json.loads((guest.evidence / "initial.json").read_text())
    assert manifest["implicit_documents"]["status"] == "limit_exceeded"
    for index in range(129):
        (guest.documents / f"seed-{index:03}.txt").unlink()
    (guest.documents / "新.md").write_text("交付")
    await guest.collector.collect("final")
    assert guest.view("readable") is False
    assert guest.view("exists") is False
    assert guest.view("text") is None


@pytest.mark.asyncio
async def test_initial_unreadable_is_recorded_but_transport_failure_faults(tmp_path):
    guest = Guest(tmp_path)
    (guest.documents / "locked").mkdir(mode=0o700)
    import os

    if os.geteuid() == 0:
        os.chown(guest.documents / "locked", 0, 0)
    await guest.collector.collect("initial")
    manifest = json.loads((guest.evidence / "initial.json").read_text())
    assert manifest["implicit_documents"]["status"] == "unreadable"
    assert manifest["implicit_documents"]["error"] == "directory_unreadable"

    async def broken(path, policy):
        raise RuntimeError("native file operation failed")

    other = tmp_path / "other"
    other.mkdir()
    # A transport fault is the controller's, never a silent zero for the agent.
    with pytest.raises(RuntimeError):
        await Guest(other, discover=broken).collector.collect("initial")


@pytest.mark.asyncio
async def test_broken_documents_do_not_fault_or_count_as_readable(tmp_path):
    guest = Guest(tmp_path)
    await guest.collector.collect("initial")
    (guest.documents / "坏.pdf").write_bytes(b"%PDF-1.4 not really")
    (guest.documents / "坏.docx").write_bytes(b"not a zip")
    (guest.documents / "坏.md").write_bytes(b"\xff\xfe\xff")
    await guest.collector.collect("final")
    assert guest.view("exists") is True
    assert guest.view("readable") is False
    assert guest.view("text") is None


@pytest.mark.asyncio
async def test_final_overflow_and_combined_text_limit_never_truncate(tmp_path):
    guest = Guest(tmp_path)
    await guest.collector.collect("initial")
    for index in range(129):
        (guest.documents / f"new-{index:03}.txt").write_text("new")
    await guest.collector.collect("final")
    assert guest.view("readable") is False and guest.view("text") is None

    other = tmp_path / "other"
    other.mkdir()
    guest = Guest(other)
    await guest.collector.collect("initial")
    (guest.documents / "a.md").write_text("字" * 40000)
    (guest.documents / "b.md").write_text("文" * 40000)
    await guest.collector.collect("final")
    assert guest.view("readable") is False and guest.view("text") is None


@pytest.mark.asyncio
async def test_large_files_are_size_only_baseline_or_fail_closed(tmp_path):
    guest = Guest(tmp_path)
    downloads = guest.root / "home/user/Downloads"
    downloads.mkdir()
    (downloads / "旧下载.pdf").write_bytes(b"0" * (9 * 1024 * 1024))
    await guest.collector.collect("initial")
    (guest.documents / "结果.md").write_text("交付")
    await guest.collector.collect("final")
    assert guest.view("text") == "[/home/user/Documents/结果.md]\n交付"
    (tmp_path / "evidence").rename(tmp_path / "first")
    guest.collector = ArtifactSnapshots(
        specs=guest.specs,
        directory=guest.evidence,
        persona_user="user",
        capture=guest.capture,
        discover=guest.discover,
    )
    await guest.collector.collect("initial")
    (guest.documents / "大.md").write_bytes(b"a" * (9 * 1024 * 1024))
    await guest.collector.collect("final")
    assert guest.view("exists") is True
    assert guest.view("readable") is False and guest.view("text") is None


def test_budget_respects_the_combined_snapshot_cap():
    def fixed(index, size):
        return dict(
            id=f"f{index}",
            target=dict(root="documents", path=f"{index}.pdf"),
            format="pdf",
            initial_state="present",
            max_bytes=size,
        )

    tight = validate_artifacts(
        [DELIVERY] + [fixed(index, 16 * 1024 * 1024) for index in range(3)]
    )
    declared = sum(spec["max_bytes"] for spec in tight)
    policy = implicit_document_policy(tight)
    assert declared + policy["max_total_bytes"] <= 64 * 1024 * 1024
    assert _extract(b"x", dict(format="text", max_chars=1))["text"] == "x"
    full = validate_artifacts(
        [dict(DELIVERY, max_bytes=16 * 1024 * 1024 - 1)]
        + [fixed(index, 16 * 1024 * 1024) for index in range(3)]
    )
    assert implicit_document_policy(full) is None


@pytest.mark.asyncio
async def test_declared_location_is_read_exactly_without_discovery(tmp_path):
    # The instruction names where to save the document: only that path counts.
    guest = Guest(tmp_path, [DECLARED])
    await guest.collector.collect("initial")
    (guest.documents / "别处.md").write_text("不在要求位置")
    await guest.collector.collect("final")
    manifest = json.loads((guest.evidence / "final.json").read_text())
    assert "implicit_documents" not in manifest
    assert "target_required" not in manifest["declarations"][0]
    assert guest.view("exists") is False and guest.view("text") is None


def test_target_required_false_is_limited_to_absent_text_deliverables():
    for bad in (
        dict(DELIVERY, format="pdf"),
        dict(DELIVERY, initial_state="present"),
        dict(DELIVERY, candidates=dict(roots=[dict(root="documents", path_prefix="")])),
        dict(DELIVERY, target_required="no"),
    ):
        with pytest.raises(ValueError):
            validate_artifacts([bad])
