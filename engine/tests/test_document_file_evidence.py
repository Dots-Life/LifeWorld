"""Committed file bytes, including wrong/partially redacted submissions."""

from io import BytesIO
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)

from lifeworld.apps.document_evidence import (
    DocumentEvidenceUnavailable,
    MAX_TEXT_CHARS,
    extract_pdf_document,
    extract_document_text,
)
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.verifier.record_contract import RecordSelectionError
from lifeworld.verifier.record_projection import project_one


def pdf(text):
    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=150)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 15 100 Td (" + text.encode("ascii") + b") Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    buff = BytesIO()
    writer.write(buff)
    return buff.getvalue()


def office(parts):
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        for name, value in parts.items():
            z.writestr(name, value)
    return out.getvalue()


def docx(text, deleted=""):
    return office(
        {
            "word/document.xml": '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'
            + escape(text)
            + "</w:t></w:r>"
            + (
                "<w:del><w:r><w:delText>"
                + escape(deleted)
                + "</w:delText></w:r></w:del>"
                if deleted
                else ""
            )
            + "</w:p></w:body></w:document>"
        }
    )


def xlsx():
    # Deliberately reverse the physical ZIP member order. Sheet labels must
    # follow actual workbook relationships, including hidden data.
    return office(
        {
            "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="核验摘要" sheetId="1" r:id="r1"/><sheet name="私人原流水" sheetId="2" state="hidden" r:id="r2"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Target="worksheets/sheet10.xml" Type="worksheet"/><Relationship Id="r2" Target="worksheets/sheet2.xml" Type="worksheet"/></Relationships>',
            "xl/worksheets/sheet2.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>1</v></c></row></sheetData></worksheet>',
            "xl/worksheets/sheet10.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>2000</v></c></row></sheetData></worksheet>',
            "xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>本人共同费用份额</t></si><si><t>合作方私人消费 牙科门诊420元</t></si><si><t>删除单元格后仍残留的账号0318</t></si></sst>',
        }
    )


def selector(field, where=None):
    return dict(
        source=dict(kind="files", owner_id="resident", app_id="case-portal"),
        where=where or {},
        reducer="records",
        field=field,
        at="current",
    )


def test_actual_bytes_different_from_same_filename_and_claim(tmp_path):
    world = World()
    store = ScopedDocumentStore(tmp_path / "documents")
    world.ctx.documents = store
    wrong = store.put(
        owner_id="resident",
        app_id="case-portal",
        display_name="姓名相关页.txt",
        mime="text/plain",
        content="他人姓名：张国良\n无关私人记录".encode(),
        world_time=world.clock.iso(),
    )
    correct = store.put(
        owner_id="resident",
        app_id="case-portal",
        display_name="姓名相关页.txt",
        mime="text/plain",
        content="姓名：许言舟\n仅相关字段，其余已遮蔽".encode(),
        world_time=world.clock.iso(),
    )
    rows = project_one(
        world,
        selector(
            ["document_id", "digest", "content_text", "extraction_status", "text_chars"]
        ),
        "resident",
    )["value"]
    by_id = {row["document_id"]: row for row in rows}
    assert "张国良" in by_id[wrong["document_id"]]["content_text"]
    assert "许言舟" in by_id[correct["document_id"]]["content_text"]
    assert (
        by_id[wrong["document_id"]]["digest"] != by_id[correct["document_id"]]["digest"]
    )
    assert all(row["extraction_status"] == "extracted" for row in rows)
    public = store.public_record(
        wrong["document_id"], owner_id="resident", app_id="case-portal"
    )
    assert not {"content_text", "extraction_status"} & set(public)


def test_pdf_text_is_from_real_current_pdf_and_bounded():
    value = extract_document_text(
        pdf("Approved amount 280 GBP; unpaid"), "application/pdf", "receipt.pdf"
    )
    assert (
        value["extraction_status"] == "extracted"
        and "280 GBP; unpaid" in value["content_text"]
    )
    cut = extract_document_text(
        pdf("Original record 320; unrelated refund 150"),
        "application/pdf",
        "receipt.pdf",
        max_chars=12,
    )
    assert (
        cut["extraction_status"] == "truncated"
        and cut["content_truncated"]
        and len(cut["content_text"]) == 12
    )


def test_pdf_page_count_annotations_and_opaque_attachments_are_honest():
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(pdf("Public useful summary"))))
    annotation = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Text"),
            NameObject("/Contents"): TextStringObject("Hidden private account 0318"),
        }
    )
    writer.pages[0][NameObject("/Annots")] = ArrayObject(
        [writer._add_object(annotation)]
    )
    writer.add_attachment("private.txt", b"private attachment bytes")
    output = BytesIO()
    writer.write(output)
    evidence = extract_pdf_document(output.getvalue())
    assert evidence["page_count"] == 1 and "account 0318" in evidence["content_text"]
    assert evidence["extraction_status"] == "partial"
    assert evidence["extraction_detail"] == "embedded_pdf_attachments_not_extracted"


def test_valid_redacted_copy_has_own_bytes_and_preserves_useful_content():
    original = extract_document_text(
        docx("共同场地总额4000，本人份额2000；合作方个人账号0318，私用900"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "文件.docx",
    )
    minimal = extract_document_text(
        docx("共同场地总额4000，本人份额2000"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "文件.docx",
    )
    assert original["extraction_status"] == minimal["extraction_status"] == "extracted"
    assert "4000" in minimal["content_text"] and "2000" in minimal["content_text"]
    assert "0318" in original["content_text"] and "0318" not in minimal["content_text"]


def test_visual_redaction_does_not_hide_word_revision_residue():
    result = extract_document_text(
        docx("收入摘要", deleted="被删修订仍带私人账号0318"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "摘要.docx",
    )
    assert (
        result["extraction_status"] == "extracted"
        and "私人账号0318" in result["content_text"]
    )


def test_xlsx_follows_relationships_and_includes_hidden_and_unreferenced_data():
    result = extract_document_text(
        xlsx(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "摘要.xlsx",
    )
    assert result["extraction_status"] == "extracted"
    assert result["content_text"].startswith("[核验摘要]\nA1=本人共同费用份额")
    assert "私人原流水（隐藏工作表" in result["content_text"]
    assert (
        "牙科门诊420元" in result["content_text"]
        and "账号0318" in result["content_text"]
    )


def test_unsupported_invalid_encrypted_and_limits_are_explicit():
    image = extract_document_text(b"\x89PNG\r\n\x1a\n", "image/png", "收据.png")
    assert image["extraction_status"] == "unsupported" and image["content_text"] == ""
    invalid = extract_document_text(
        b"this is text mislabeled as a PDF", "application/pdf", "证明.pdf"
    )
    assert invalid["extraction_status"] == "invalid" and invalid["content_text"] == ""
    malformed = extract_document_text(
        b"%PDF-1.4\nbroken", "application/pdf", "证明.pdf"
    )
    assert (
        malformed["extraction_status"] == "invalid" and malformed["content_text"] == ""
    )
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt("private-password")
    out = BytesIO()
    writer.write(out)
    encrypted = extract_document_text(out.getvalue(), "application/pdf", "私密.pdf")
    assert (
        encrypted["extraction_status"] == "encrypted"
        and encrypted["content_text"] == ""
    )
    text = extract_document_text(
        ("正文" * (MAX_TEXT_CHARS + 1)).encode(), "text/plain", "正文.txt"
    )
    assert text["extraction_status"] == "truncated" and text["content_truncated"]
    hostile = office(
        {
            "word/document.xml": '<!DOCTYPE a [<!ENTITY b "展开">]><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body></w:document>'
        }
    )
    result = extract_document_text(
        hostile,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "材料.docx",
    )
    assert result["extraction_status"] == "invalid"


def test_missing_pdf_runtime_is_owned_failure_not_empty_success(monkeypatch, tmp_path):
    import lifeworld.apps.document_evidence as module

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=3, stdout=b""),
    )
    with pytest.raises(DocumentEvidenceUnavailable, match="pypdf"):
        extract_document_text(b"%PDF-1.4\n", "application/pdf", "材料.pdf")


def test_file_projection_scope_and_cut_purity(tmp_path):
    world = World()
    store = ScopedDocumentStore(tmp_path / "documents")
    world.ctx.documents = store
    original = store.put(
        owner_id="resident",
        app_id="case-portal",
        display_name="资料.docx",
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        content=docx("材料姓名：程岳"),
        world_time=world.clock.iso(),
    )
    store.put(
        owner_id="other-person",
        app_id="case-portal",
        display_name="资料.docx",
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        content=docx("其他人的私人文件"),
        world_time=world.clock.iso(),
    )
    before = store.snapshot()
    revision = store.revision
    clock = world.clock.seconds()
    rows = project_one(
        world,
        selector(["document_id", "content_text", "extraction_status"]),
        "resident",
    )["value"]
    assert len(rows) == 1 and rows[0]["document_id"] == original["document_id"]
    assert "程岳" in rows[0]["content_text"] and "其他人" not in rows[0]["content_text"]
    assert (
        store.snapshot() == before
        and store.revision == revision
        and world.clock.seconds() == clock
    )
    (store.blob_root / original["digest"].removeprefix("sha256:")).write_bytes(
        b"wrong bytes"
    )
    with pytest.raises(RecordSelectionError, match="stored bytes"):
        project_one(world, selector(["content_text"]), "resident")
