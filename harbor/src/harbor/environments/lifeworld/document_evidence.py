"""Engine-private, bounded text extraction from the bytes actually committed.

This module is not an App capability. It never follows document links, executes
macros, performs OCR, or substitutes a filename/author description for content.
"""

from __future__ import annotations

import json
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

MAX_DOCUMENT_BYTES = 12 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
MAX_ZIP_MEMBERS = 256
MAX_ZIP_BYTES = 8 * 1024 * 1024
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_PDF_PAGES = 32
MAX_PDF_TEXT_BYTES = 4 * MAX_TEXT_CHARS + 4096
PDF_TIMEOUT_SEC = 8


class DocumentEvidenceUnavailable(RuntimeError):
    """The declared verifier extraction capability is absent or broken."""


class _InvalidDocument(ValueError):
    pass


class _DocumentLimit(ValueError):
    pass


def _result(text="", status="extracted", kind="text", detail="", truncated=False):
    return dict(
        content_text=text,
        extraction_status=status,
        extraction_format=kind,
        extraction_detail=detail,
        content_truncated=truncated,
        text_chars=len(text),
    )


def _bounded(text, kind, *, detail="", partial=False, max_chars=MAX_TEXT_CHARS):
    if len(text) > max_chars:
        return _result(
            text[:max_chars], "truncated", kind, detail or "text_limit", True
        )
    return _result(
        text,
        "partial" if partial else "extracted" if text.strip() else "empty",
        kind,
        detail,
    )


def _xml(raw):
    if len(raw) > MAX_XML_BYTES:
        raise _DocumentLimit("xml_part_limit")
    try:
        text = (
            raw.decode("utf-16")
            if raw[:2] in {b"\xff\xfe", b"\xfe\xff"}
            else raw.decode("utf-8-sig")
        )
    except UnicodeError as exc:
        raise _InvalidDocument("invalid_xml_encoding") from exc
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise _InvalidDocument("document_type_declarations_not_allowed")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise _InvalidDocument("invalid_xml") from exc
    if sum(1 for _ in root.iter()) > 100_000:
        raise _DocumentLimit("xml_node_limit")
    return root


def _part(archive, name):
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise _InvalidDocument("missing_office_part") from exc
    if info.file_size > MAX_XML_BYTES:
        raise _DocumentLimit("xml_part_limit")
    with archive.open(info) as stream:
        raw = stream.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise _DocumentLimit("xml_part_limit")
    return _xml(raw)


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _paragraphs(root):
    lines = []
    for paragraph in root.iter():
        if _local(paragraph.tag) != "p":
            continue
        text = "".join(
            child.text or ""
            if _local(child.tag) in {"t", "delText"}
            else "\t"
            if _local(child.tag) == "tab"
            else "\n"
            if _local(child.tag) in {"br", "cr"}
            else ""
            for child in paragraph.iter()
        )
        if text:
            lines.append(text)
    return "\n".join(lines)


def _sheet_order(archive, names, workbook):
    relationships = _part(archive, "xl/_rels/workbook.xml.rels")
    mapping = {}
    for link in relationships:
        identity = link.attrib.get("Id", "")
        target = link.attrib.get("Target", "")
        if not identity or identity in mapping:
            raise _InvalidDocument("invalid_workbook_relationship")
        if link.attrib.get("TargetMode") == "External":
            mapping[identity] = None
            continue
        resolved = posixpath.normpath(
            target.lstrip("/") if target.startswith("/") else "xl/" + target
        )
        if not resolved.startswith("xl/") or resolved not in names:
            raise _InvalidDocument("invalid_workbook_part_target")
        mapping[identity] = resolved
    result = []
    for sheet in workbook.iter():
        if _local(sheet.tag) != "sheet":
            continue
        rid = next((v for k, v in sheet.attrib.items() if _local(k) == "id"), None)
        name = mapping.get(rid)
        if name is None:
            raise _InvalidDocument("missing_or_external_worksheet")
        title = sheet.attrib.get("name", name)
        if sheet.attrib.get("state") in {"hidden", "veryHidden"}:
            title += "（隐藏工作表，仍随文件共享）"
        result.append((name, title))
    referenced = {name for name, title in result}
    for name in sorted(
        x
        for x in names
        if re.fullmatch(r"xl/worksheets/sheet[^/]*\.xml", x) and x not in referenced
    ):
        result.append((name, "未引用工作表：" + name))
    return result


def _date_styles(archive, names):
    if "xl/styles.xml" not in names:
        return {}
    root = _part(archive, "xl/styles.xml")
    formats = {}
    for node in root.iter():
        if _local(node.tag) == "numFmt":
            formats[node.attrib.get("numFmtId", "")] = node.attrib.get("formatCode", "")
    result = {}
    xfs = next((x for x in root if _local(x.tag) == "cellXfs"), None)
    for i, node in enumerate(xfs if xfs is not None else []):
        value = node.attrib.get("numFmtId", "")
        code = re.sub(r'"[^"\n]*"|\\.', "", formats.get(value, "").lower())
        if value in {"14", "15", "16", "17"} or any(c in code for c in ["yy", "dd"]):
            result[str(i)] = "datetime" if "h" in code or "s" in code else "date"
        elif value == "22":
            result[str(i)] = "datetime"
        elif (
            value in {"18", "19", "20", "21", "45", "46", "47"}
            or "h" in code
            and "s" in code
        ):
            result[str(i)] = "time"
    return result


def _format_excel_number(value, style, date1904):
    if not style:
        return value
    try:
        serial = float(value)
        # Excel's fictitious leap day has no civil datetime equivalent.
        if not date1904 and 60 <= serial < 61:
            return "1900-02-29（表格原始日期）"
        moment = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)
        if not date1904 and serial < 60:
            serial += 1
        moment += timedelta(days=serial)
    except (ValueError, OverflowError) as exc:
        raise _InvalidDocument("invalid_excel_date") from exc
    return moment.strftime(
        "%H:%M:%S"
        if style == "time"
        else "%Y-%m-%d %H:%M:%S"
        if style == "datetime"
        else "%Y-%m-%d"
    )


def _office(raw, *, max_chars):
    try:
        with ZipFile(BytesIO(raw)) as archive:
            infos = archive.infolist()
            if (
                len(infos) > MAX_ZIP_MEMBERS
                or sum(x.file_size for x in infos) > MAX_ZIP_BYTES
            ):
                raise _DocumentLimit("office_archive_limit")
            names = [x.filename for x in infos]
            if len(names) != len(set(names)):
                raise _InvalidDocument("duplicate_office_parts")
            if any(x.flag_bits & 1 for x in infos):
                return _result(
                    status="encrypted", kind="office", detail="encrypted_archive"
                )
            if "[Content_Types].xml" not in names:
                return _result(
                    status="unsupported", kind="zip", detail="not_an_office_document"
                )
            _part(archive, "[Content_Types].xml")
            is_word = "word/document.xml" in names
            is_sheet = "xl/workbook.xml" in names
            if is_word == is_sheet:
                return _result(
                    status="unsupported",
                    kind="office",
                    detail="unknown_or_ambiguous_office_container",
                )
            partial = any(
                name.endswith(".bin")
                or name.startswith(
                    ("word/embeddings/", "xl/embeddings/", "word/media/", "xl/media/")
                )
                for name in names
            )
            if is_word:
                main = _part(archive, "word/document.xml")
                if _local(main.tag) != "document":
                    raise _InvalidDocument("invalid_word_document_root")
                parts = [("正文", _paragraphs(main))]
                for name in sorted(names):
                    if name == "word/document.xml":
                        continue
                    if re.fullmatch(
                        r"word/(?:header\d*|footer\d*|footnotes|endnotes|comments)\.xml",
                        name,
                    ):
                        parts.append((name, _paragraphs(_part(archive, name))))
                    elif name.startswith("customXml/") and name.endswith(".xml"):
                        parts.append(
                            (
                                name + "（文件内附加数据）",
                                " ".join(_part(archive, name).itertext()),
                            )
                        )
                text = "\n\n".join(
                    "[" + title + "]\n" + text for title, text in parts if text
                )
                return _bounded(
                    text,
                    "docx",
                    partial=partial,
                    detail="embedded_content_not_extracted" if partial else "",
                    max_chars=max_chars,
                )
            workbook = _part(archive, "xl/workbook.xml")
            if _local(workbook.tag) != "workbook":
                raise _InvalidDocument("invalid_workbook_root")
            shared = []
            if "xl/sharedStrings.xml" in names:
                for item in _part(archive, "xl/sharedStrings.xml").iter():
                    if _local(item.tag) == "si":
                        shared.append(
                            "".join(
                                x.text or ""
                                for x in item.iter()
                                if _local(x.tag) == "t"
                            )
                        )
            ordered_sheets = _sheet_order(archive, names, workbook)
            styles = _date_styles(archive, names)
            date1904 = any(
                _local(x.tag) == "workbookPr"
                and x.attrib.get("date1904") in {"1", "true"}
                for x in workbook
            )
            lines = []
            for name, sheet_title in ordered_sheets:
                worksheet = _part(archive, name)
                if _local(worksheet.tag) != "worksheet":
                    raise _InvalidDocument("invalid_worksheet_root")
                lines.append("[" + sheet_title + "]")
                for row in worksheet.iter():
                    if _local(row.tag) != "row":
                        continue
                    cells = []
                    for cell in row:
                        if _local(cell.tag) != "c":
                            continue
                        values = [
                            x.text or "" for x in cell.iter() if _local(x.tag) == "v"
                        ]
                        text = "".join(
                            x.text or "" for x in cell.iter() if _local(x.tag) == "t"
                        )
                        if cell.attrib.get("t") == "s":
                            try:
                                index = int(values[0])
                                if index < 0:
                                    raise IndexError
                                text = shared[index]
                            except (IndexError, ValueError) as exc:
                                raise _InvalidDocument(
                                    "invalid_shared_string_reference"
                                ) from exc
                        elif not text:
                            text = " ".join(values)
                            if cell.attrib.get("t", "n") == "n" and values:
                                text = _format_excel_number(
                                    text, styles.get(cell.attrib.get("s", "")), date1904
                                )
                        formulas = [
                            x.text or "" for x in cell.iter() if _local(x.tag) == "f"
                        ]
                        if formulas:
                            text += " [公式=" + "; ".join(formulas) + "]"
                        cells.append(
                            (
                                cell.attrib.get("r", "") + "="
                                if cell.attrib.get("r")
                                else ""
                            )
                            + text
                        )
                    lines.append("\t".join(cells))
                if sum(map(len, lines)) > max_chars:
                    break
            # Shared-string remnants and comments still travel with a shared
            # workbook even when hidden/unreferenced in its visible cells.
            if shared:
                lines.append(
                    "[文件内共享字符串表，包括未引用内容]\n" + "\n".join(shared)
                )
            for name in sorted(names):
                if (
                    re.fullmatch(r"xl/comments\d*\.xml", name)
                    or name.startswith("customXml/")
                    and name.endswith(".xml")
                ):
                    lines.append(
                        "[" + name + "]\n" + " ".join(_part(archive, name).itertext())
                    )
            return _bounded(
                "\n".join(lines),
                "xlsx",
                partial=partial,
                detail="embedded_content_not_extracted" if partial else "",
                max_chars=max_chars,
            )
    except (BadZipFile, RuntimeError) as exc:
        raise _InvalidDocument("invalid_office_archive") from exc


def extract_pdf_document(raw, *, max_chars=MAX_TEXT_CHARS):
    """Bounded private PDF evidence including its actual parsed page count."""
    if (
        type(raw) is not bytes
        or type(max_chars) is not int
        or not 1 <= max_chars <= MAX_TEXT_CHARS
    ):
        raise ValueError("invalid PDF extraction input")
    if len(raw) > MAX_DOCUMENT_BYTES:
        return {
            **_result(
                status="limit_exceeded", kind="pdf", detail="document_byte_limit"
            ),
            "page_count": None,
        }
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "--pdf-worker",
                str(max_chars),
            ],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=PDF_TIMEOUT_SEC,
            env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            **_result(status="limit_exceeded", kind="pdf", detail="pdf_time_limit"),
            "page_count": None,
        }
    except OSError as exc:
        raise DocumentEvidenceUnavailable(
            "PDF evidence worker could not start"
        ) from exc
    if result.returncode == 3:
        raise DocumentEvidenceUnavailable(
            "PDF evidence requires the declared pypdf runtime dependency"
        )
    if result.returncode == 4:
        raise DocumentEvidenceUnavailable(
            "PDF advanced-font evidence requires an available Poppler pdftotext runtime"
        )
    if result.returncode < 0:
        return {
            **_result(
                status="limit_exceeded", kind="pdf", detail="pdf_worker_resource_limit"
            ),
            "page_count": None,
        }
    if result.returncode != 0 or len(result.stdout) > 6 * max_chars + 4096:
        raise DocumentEvidenceUnavailable(
            "PDF evidence worker failed its bounded output contract"
        )
    try:
        value = json.loads(result.stdout)
    except (UnicodeError, ValueError) as exc:
        raise DocumentEvidenceUnavailable(
            "PDF evidence worker returned invalid output"
        ) from exc
    if (
        type(value) is not dict
        or set(value) != set(_result()) | {"page_count"}
        or type(value["content_text"]) is not str
        or len(value["content_text"]) > max_chars
    ):
        raise DocumentEvidenceUnavailable(
            "PDF evidence worker returned an invalid record"
        )
    if value["page_count"] is not None and (
        type(value["page_count"]) is not int or value["page_count"] < 0
    ):
        raise DocumentEvidenceUnavailable(
            "PDF evidence worker returned an invalid page count"
        )
    return value


def extract_document_text(
    content: bytes, mime: str, display_name: str, *, max_chars=MAX_TEXT_CHARS
):
    """Return honest scalar evidence; unsupported bytes never become prose."""
    if (
        type(content) is not bytes
        or type(mime) is not str
        or type(display_name) is not str
    ):
        raise TypeError("document extraction requires committed bytes and metadata")
    if type(max_chars) is not int or not 1 <= max_chars <= MAX_TEXT_CHARS:
        raise ValueError("invalid document text limit")
    if len(content) > MAX_DOCUMENT_BYTES:
        return _result(
            status="limit_exceeded", kind="unknown", detail="document_byte_limit"
        )
    if content.startswith(b"%PDF-"):
        return {
            key: value
            for key, value in extract_pdf_document(content, max_chars=max_chars).items()
            if key != "page_count"
        }
    if content.startswith(b"PK\x03\x04"):
        try:
            return _office(content, max_chars=max_chars)
        except _InvalidDocument as exc:
            return _result(status="invalid", kind="office", detail=str(exc))
        except _DocumentLimit as exc:
            return _result(status="limit_exceeded", kind="office", detail=str(exc))
    suffix = Path(display_name).suffix.lower()
    if mime == "application/pdf" or suffix == ".pdf":
        return _result(status="invalid", kind="pdf", detail="pdf_signature_missing")
    if suffix in {".docx", ".xlsx"} or mime in {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }:
        return _result(
            status="invalid", kind="office", detail="office_container_missing"
        )
    if mime.startswith("image/") or content.startswith(
        (b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
    ):
        return _result(
            status="unsupported",
            kind="image",
            detail="image_text_requires_visual_review_no_ocr",
        )
    text_type = (
        mime.startswith("text/")
        or mime in {"application/json", "application/xml"}
        or suffix in {".txt", ".md", ".csv", ".json", ".ics", ".xml", ".html", ".htm"}
    )
    if not text_type:
        return _result(
            status="unsupported", kind="unknown", detail="document_format_not_supported"
        )
    try:
        text = (
            content.decode("utf-16")
            if content[:2] in {b"\xff\xfe", b"\xfe\xff"}
            else content.decode("utf-8-sig")
        )
    except UnicodeError:
        return _result(
            status="invalid", kind="text", detail="unsupported_text_encoding"
        )
    if "\x00" in text:
        return _result(status="invalid", kind="text", detail="binary_content_not_text")
    return _bounded(text, "text", max_chars=max_chars)


def _pdf_page_needs_poppler(page):
    """pypdf 5.9 cannot decode font Encoding CMap streams, including in Forms."""
    from pypdf.generic import StreamObject

    def resolve(value):
        return value.get_object() if hasattr(value, "get_object") else value

    pending = [page.get("/Resources", {})]
    visited = set()
    while pending:
        resources = resolve(pending.pop())
        if not isinstance(resources, dict):
            raise _InvalidDocument("invalid_pdf_resources")
        identity = id(resources)
        if identity in visited:
            continue
        visited.add(identity)
        fonts = resolve(resources.get("/Font", {}))
        objects = resolve(resources.get("/XObject", {}))
        if not isinstance(fonts, dict) or not isinstance(objects, dict):
            raise _InvalidDocument("invalid_pdf_resources")
        for reference in fonts.values():
            font = resolve(reference)
            if not isinstance(font, dict):
                raise _InvalidDocument("invalid_pdf_font")
            encoding = font.get("/Encoding")
            if isinstance(resolve(encoding), StreamObject):
                return True
        for reference in objects.values():
            obj = resolve(reference)
            if not isinstance(obj, dict):
                raise _InvalidDocument("invalid_pdf_xobject")
            if obj.get("/Subtype") == "/Form":
                pending.append(obj.get("/Resources", {}))
    return False


def _pdf_poppler_page_text(raw, page_number):
    """Read one page from the same bytes, bounded by the private worker limits."""
    extractor = shutil.which("pdftotext")
    if extractor is None:
        raise DocumentEvidenceUnavailable("Poppler pdftotext is unavailable")
    # stdout is a file rather than an unbounded PIPE. The worker's inherited
    # RLIMIT_FSIZE also constrains Poppler before the parent reads any output.
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(
                [
                    extractor,
                    "-f",
                    str(page_number),
                    "-l",
                    str(page_number),
                    "-enc",
                    "UTF-8",
                    "-nopgbrk",
                    "-",
                    "-",
                ],
                input=raw,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=PDF_TIMEOUT_SEC,
                env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise _DocumentLimit("pdf_time_limit") from exc
        except OSError as exc:
            raise DocumentEvidenceUnavailable(
                "PDF text extractor could not start"
            ) from exc
        size = output.tell()
        if size >= MAX_PDF_TEXT_BYTES:
            raise _DocumentLimit("pdf_text_byte_limit")
        if result.returncode < 0:
            raise _DocumentLimit("pdf_worker_resource_limit")
        if result.returncode != 0:
            raise DocumentEvidenceUnavailable(
                "PDF advanced-font text extraction failed"
            )
        output.seek(0)
        try:
            return output.read(MAX_PDF_TEXT_BYTES).decode("utf-8")
        except UnicodeError as exc:
            raise DocumentEvidenceUnavailable(
                "PDF text extractor returned invalid UTF-8"
            ) from exc


def _pdf_worker(max_chars):
    # These limits constrain untrusted PDF decompression and recursive objects.
    # They apply only in this fresh verifier subprocess, never to the Engine.
    import logging
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PDF_TEXT_BYTES, MAX_PDF_TEXT_BYTES))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    logging.disable(logging.CRITICAL)
    try:
        from pypdf import PdfReader
    except ImportError:
        raise SystemExit(3)
    count = None
    raw = sys.stdin.buffer.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw) > MAX_DOCUMENT_BYTES:
        result = _result(
            status="limit_exceeded", kind="pdf", detail="document_byte_limit"
        )
    else:
        try:
            reader = PdfReader(BytesIO(raw), strict=True)
            if reader.is_encrypted:
                result = _result(
                    status="encrypted", kind="pdf", detail="pdf_password_required"
                )
            else:
                chunks = []
                count = len(reader.pages)
                for i in range(min(count, MAX_PDF_PAGES)):
                    page = reader.pages[i]
                    chunks.append(
                        _pdf_poppler_page_text(raw, i + 1)
                        if _pdf_page_needs_poppler(page)
                        else page.extract_text() or ""
                    )
                    for reference in page.get("/Annots", []):
                        annotation = reference.get_object()
                        values = [
                            str(annotation[key])
                            for key in ["/Contents", "/T", "/Subj", "/V"]
                            if key in annotation
                        ]
                        if values:
                            chunks.append("[页面批注/表单内容]\n" + "\n".join(values))
                    if sum(map(len, chunks)) > max_chars:
                        break
                text = "\n".join(chunks)
                extracted_pages = i + 1 if count else 0
                partial_pages = count > extracted_pages
                fields = reader.get_fields()
                if fields:
                    text += "\n[文件内表单字段]\n" + "\n".join(
                        str(name) + "=" + str(field.get("/V", ""))
                        for name, field in fields.items()
                    )
                root = reader.trailer["/Root"]
                names = root.get("/Names", {})
                if hasattr(names, "get_object"):
                    names = names.get_object()
                opaque = bool(root.get("/AF") or names.get("/EmbeddedFiles"))
                result = _bounded(text, "pdf", max_chars=max_chars)
                if partial_pages and result["extraction_status"] != "truncated":
                    result.update(
                        extraction_status="truncated",
                        extraction_detail="pdf_page_or_text_limit",
                        content_truncated=True,
                    )
                elif opaque and result["extraction_status"] != "truncated":
                    result.update(
                        extraction_status="partial",
                        extraction_detail="embedded_pdf_attachments_not_extracted",
                    )
        except DocumentEvidenceUnavailable:
            raise SystemExit(4)
        except _DocumentLimit as exc:
            result = _result(status="limit_exceeded", kind="pdf", detail=str(exc))
        except MemoryError:
            result = _result(
                status="limit_exceeded", kind="pdf", detail="pdf_memory_limit"
            )
        except Exception as exc:
            # Parser failures are explicit content failures; dependency/process
            # faults use separate exits and are never converted into success.
            from pypdf.errors import PdfReadError, PdfStreamError

            if not isinstance(
                exc,
                (
                    PdfReadError,
                    PdfStreamError,
                    ValueError,
                    TypeError,
                    KeyError,
                    IndexError,
                    RecursionError,
                    UnicodeError,
                ),
            ):
                raise
            result = _result(
                status="invalid", kind="pdf", detail="invalid_pdf_structure"
            )
    result["page_count"] = count
    sys.stdout.write(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--pdf-worker":
        raise SystemExit("Use the Engine-private document evidence API")
    value = int(sys.argv[2])
    if not 1 <= value <= MAX_TEXT_CHARS:
        raise SystemExit("invalid text limit")
    _pdf_worker(value)
