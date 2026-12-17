"""Advanced font encodings must preserve real PDF text or fail explicitly."""

import shutil
import subprocess
from io import BytesIO
from types import SimpleNamespace

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from lifeworld.apps import document_evidence as evidence
from tests.pdf_fixture import pdf

# Poppler ships in the Engine image (build_engine_image.sh); these tests must
# pass there. A host without it can only show the explicit-unavailable path.
needs_poppler = pytest.mark.skipif(
    shutil.which("pdftotext") is None,
    reason="host lacks Poppler pdftotext; must pass in the Engine image",
)


@needs_poppler
def test_real_shared_writer_preserves_chinese_and_amount():
    text = "实名课程培训费：620元，含材料；保留中文金额。"
    content = pdf("中文材料核验", [text])
    page = PdfReader(BytesIO(content), strict=True).pages[0]
    assert evidence._pdf_page_needs_poppler(page)
    result = evidence.extract_pdf_document(content)
    assert result["extraction_status"] == "extracted"
    assert result["page_count"] == 1
    assert text in result["content_text"]
    cut = evidence.extract_pdf_document(content, max_chars=5)
    assert cut["extraction_status"] == "truncated"
    assert cut["content_text"] == result["content_text"][:5]
    assert cut["content_truncated"] is True


@needs_poppler
def test_advanced_font_page_limit_and_encryption_remain_explicit():
    source = PdfReader(BytesIO(pdf("中文核验", ["课程费620元"])), strict=True)
    writer = PdfWriter()
    for _ in range(evidence.MAX_PDF_PAGES + 1):
        writer.add_page(source.pages[0])
    output = BytesIO()
    writer.write(output)
    result = evidence.extract_pdf_document(output.getvalue())
    assert result["page_count"] == evidence.MAX_PDF_PAGES + 1
    assert result["extraction_status"] == "truncated"
    assert result["extraction_detail"] == "pdf_page_or_text_limit"
    assert result["content_text"].count("课程费620元") == evidence.MAX_PDF_PAGES
    writer.encrypt("private-password")
    encrypted = BytesIO()
    writer.write(encrypted)
    result = evidence.extract_pdf_document(encrypted.getvalue())
    assert result["extraction_status"] == "encrypted"
    assert result["content_text"] == ""


def test_stream_encoding_in_nested_form_resources_is_detected():
    encoding = DecodedStreamObject()
    encoding.set_data(b"font encoding CMap")
    nested_resources = DictionaryObject(
        {
            NameObject("/Font"): DictionaryObject(
                {
                    NameObject("/F1"): DictionaryObject(
                        {NameObject("/Encoding"): encoding}
                    )
                }
            )
        }
    )
    form = DictionaryObject(
        {
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/Resources"): nested_resources,
        }
    )
    page = {"/Resources": {"/XObject": {"/Nested": form}}}
    assert evidence._pdf_page_needs_poppler(page)
    assert not evidence._pdf_page_needs_poppler({"/Resources": {}})


def test_missing_advanced_font_extractor_is_not_success(monkeypatch):
    monkeypatch.setattr(evidence.shutil, "which", lambda _: None)
    with pytest.raises(evidence.DocumentEvidenceUnavailable, match="pdftotext"):
        evidence._pdf_poppler_page_text(b"%PDF-1.4\n", 1)
    # The isolated-worker failure also propagates as unavailable to its caller.
    monkeypatch.setattr(
        evidence.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=4, stdout=b""),
    )
    with pytest.raises(evidence.DocumentEvidenceUnavailable, match="Poppler"):
        evidence.extract_pdf_document(b"%PDF-1.4\n")


@pytest.mark.parametrize(
    "failure", ["timeout", "output_limit", "signal", "bad_utf8", "error"]
)
def test_poppler_resource_and_runtime_failures_are_explicit(monkeypatch, failure):
    monkeypatch.setattr(evidence.shutil, "which", lambda _: "/usr/bin/pdftotext")

    def run(argv, **kwargs):
        assert argv[1:5] == ["-f", "3", "-l", "3"]
        assert kwargs["input"] == b"actual PDF bytes"
        assert kwargs["timeout"] == evidence.PDF_TIMEOUT_SEC
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "output_limit":
            kwargs["stdout"].write(b"x" * evidence.MAX_PDF_TEXT_BYTES)
        elif failure == "bad_utf8":
            kwargs["stdout"].write(b"\xff")
        return SimpleNamespace(
            returncode=-9 if failure == "signal" else 1 if failure == "error" else 0
        )

    monkeypatch.setattr(evidence.subprocess, "run", run)
    if failure in {"timeout", "output_limit", "signal"}:
        with pytest.raises(evidence._DocumentLimit):
            evidence._pdf_poppler_page_text(b"actual PDF bytes", 3)
    else:
        with pytest.raises(evidence.DocumentEvidenceUnavailable):
            evidence._pdf_poppler_page_text(b"actual PDF bytes", 3)
