"""Bounded visual evidence from committed bytes; no URLs, OCR or model calls.

This module is mirrored into Harbor. The Engine produces selected file media;
the controller validates it again before sending image content to a Judge.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

SCHEMA_ID = "lifeworld.file-visual-evidence.v1"
MAX_IMAGE_BYTES = 3 * 1024 * 1024
MAX_MEDIA_BYTES = 4 * 1024 * 1024
MAX_MEDIA_ITEMS = 8
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_SIDE = 8192
PDF_RENDER_TIMEOUT = 12


class MediaEvidenceUnavailable(ValueError):
    """Evidence cannot presently be verified; never an Agent-quality zero."""


def image_info(content):
    if not 0 < len(content) <= MAX_IMAGE_BYTES:
        raise MediaEvidenceUnavailable("image_byte_limit")
    try:
        from PIL import Image
    except ImportError as error:
        raise MediaEvidenceUnavailable("image_decoder_unavailable") from error
    try:
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            if (
                width <= 0
                or height <= 0
                or width > MAX_IMAGE_SIDE
                or height > MAX_IMAGE_SIDE
                or width * height > MAX_IMAGE_PIXELS
            ):
                raise MediaEvidenceUnavailable("image_pixel_limit")
            if (
                image.format not in {"PNG", "JPEG"}
                or getattr(image, "n_frames", 1) != 1
            ):
                raise MediaEvidenceUnavailable("visual_format_not_supported")
            mime = "image/png" if image.format == "PNG" else "image/jpeg"
            image.verify()
        with Image.open(BytesIO(content)) as image:
            image.load()
        return mime, width, height
    except MediaEvidenceUnavailable:
        raise
    except Image.DecompressionBombError as error:
        raise MediaEvidenceUnavailable("image_pixel_limit") from error
    except (OSError, ValueError, SyntaxError) as error:
        raise ValueError("invalid_image_bytes") from error


def _image(content, document_id, page):
    mime, width, height = image_info(content)
    return {
        "media_id": f"{document_id}:page:{page}",
        "page": page,
        "mime": mime,
        "digest": "sha256:" + sha256(content).hexdigest(),
        "width": width,
        "height": height,
        "data_url": "data:"
        + mime
        + ";base64,"
        + base64.b64encode(content).decode("ascii"),
    }


def _bundle(record, status, detail="", images=None, renderer=""):
    return {
        "schema_id": SCHEMA_ID,
        "document_id": record["document_id"],
        "document_digest": record["digest"],
        "owner_id": record["owner_id"],
        "app_id": record["app_id"],
        "status": status,
        "detail": detail,
        "images": images or [],
        "renderer": renderer,
    }


def _render_pdf(content, record):
    from .document_evidence import DocumentEvidenceUnavailable, extract_pdf_document

    try:
        parsed = extract_pdf_document(content, max_chars=1)
    except DocumentEvidenceUnavailable as error:
        return _bundle(record, "unavailable", "pdf_parser_unavailable:" + str(error))
    if parsed["extraction_status"] == "invalid":
        return _bundle(record, "invalid", parsed["extraction_detail"])
    if parsed["extraction_status"] == "encrypted":
        return _bundle(
            record, "unavailable", "encrypted_pdf_visual_evidence_unavailable"
        )
    pages = parsed.get("page_count")
    if type(pages) is not int or not 1 <= pages <= MAX_MEDIA_ITEMS:
        return _bundle(record, "unavailable", "pdf_page_limit_or_unknown_count")
    renderer = shutil.which("pdftoppm")
    if renderer is None:
        return _bundle(record, "unavailable", "pdf_renderer_unavailable")
    try:
        version = subprocess.run(
            [renderer, "-v"], capture_output=True, timeout=2, check=False
        )
        version_line = (
            (version.stderr or version.stdout)
            .decode(errors="replace")
            .splitlines()[0][:240]
        )
        with tempfile.TemporaryDirectory(prefix="lifeworld-visual-pdf-") as directory:
            root = Path(directory)
            source = root / "source.pdf"
            source.write_bytes(content)
            with (root / "renderer.stderr").open("wb") as errors:
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        __name__,
                        "--pdf-render",
                        renderer,
                        str(source),
                        str(root / "page"),
                        str(pages),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=errors,
                    timeout=PDF_RENDER_TIMEOUT,
                    check=False,
                )
            # Poppler may exit successfully while producing blank pages when a
            # CID language map/font is missing. Such output is not the original
            # document's visual evidence.
            with (root / "renderer.stderr").open("rb") as errors:
                diagnostic = errors.read(8192)
            if any(
                marker in diagnostic
                for marker in (
                    b"Syntax Error",
                    b"Missing language pack",
                    b"Unknown font",
                    b"No font in show",
                )
            ):
                return _bundle(
                    record,
                    "unavailable",
                    "pdf_renderer_incomplete_document",
                    renderer=version_line,
                )
            if result.returncode:
                return _bundle(
                    record,
                    "unavailable",
                    "pdf_render_failed_or_limited",
                    renderer=version_line,
                )
            paths = sorted(
                root.glob("page-*.png"), key=lambda p: int(p.stem.split("-")[-1])
            )
            if (
                len(paths) != pages
                or sum(p.stat().st_size for p in paths) > MAX_MEDIA_BYTES
            ):
                return _bundle(
                    record,
                    "unavailable",
                    "pdf_render_incomplete_or_byte_limit",
                    renderer=version_line,
                )
            images = [
                _image(path.read_bytes(), record["document_id"], i + 1)
                for i, path in enumerate(paths)
            ]
            return _bundle(record, "ready", images=images, renderer=version_line)
    except (
        OSError,
        subprocess.TimeoutExpired,
        MediaEvidenceUnavailable,
        ValueError,
        IndexError,
    ):
        return _bundle(record, "unavailable", "pdf_render_unavailable_or_limited")


def build_visual_evidence(content, record, extracted):
    """Only the controller-selected actual file reaches this producer."""
    if "sha256:" + sha256(content).hexdigest() != record["digest"]:
        raise MediaEvidenceUnavailable("source_document_digest_mismatch")
    if content.startswith(b"%PDF-"):
        return _render_pdf(content, record)
    if record["mime"].split(";", 1)[0] == "application/pdf" or record[
        "display_name"
    ].lower().endswith(".pdf"):
        return _bundle(record, "invalid", "pdf_signature_missing")
    image_like = record["mime"].startswith("image/") or content.startswith(
        (b"\x89PNG", b"\xff\xd8\xff", b"GIF8")
    )
    if image_like:
        try:
            return _bundle(
                record, "ready", images=[_image(content, record["document_id"], 1)]
            )
        except MediaEvidenceUnavailable as error:
            return _bundle(record, "unavailable", str(error))
        except ValueError:
            return _bundle(record, "invalid", "invalid_image_bytes")
    if extracted["extraction_status"] in {"extracted", "empty"} and not extracted.get(
        "content_truncated"
    ):
        return _bundle(record, "not_required", "complete_text_evidence")
    if extracted["extraction_status"] == "invalid" and extracted.get(
        "extraction_detail"
    ) not in {"unsupported_text_encoding"}:
        return _bundle(
            record, "invalid", extracted.get("extraction_detail", "invalid_document")
        )
    return _bundle(
        record,
        "unavailable",
        "document_content_not_fully_verifiable:" + extracted["extraction_status"],
    )


def validate_visual_evidence(raw, *, document_id, document_digest, owner_id, app_id):
    """Validate an Engine files-source envelope, not arbitrary Agent content."""
    if type(raw) is not str or len(raw) > (MAX_MEDIA_BYTES * 4 // 3) + 65536:
        raise MediaEvidenceUnavailable("invalid_visual_envelope_size")
    try:
        bundle = json.loads(raw)
    except (ValueError, TypeError) as error:
        raise MediaEvidenceUnavailable("invalid_visual_envelope") from error
    fields = {
        "schema_id",
        "document_id",
        "document_digest",
        "owner_id",
        "app_id",
        "status",
        "detail",
        "images",
        "renderer",
    }
    if (
        type(bundle) is not dict
        or set(bundle) != fields
        or bundle["schema_id"] != SCHEMA_ID
        or bundle["document_id"] != document_id
        or bundle["document_digest"] != document_digest
        or bundle["owner_id"] != owner_id
        or bundle["app_id"] != app_id
    ):
        raise MediaEvidenceUnavailable("visual_document_binding_mismatch")
    if (
        type(bundle["detail"]) is not str
        or len(bundle["detail"]) > 1024
        or type(bundle["renderer"]) is not str
        or len(bundle["renderer"]) > 240
    ):
        raise MediaEvidenceUnavailable("invalid_visual_provenance")
    status = bundle["status"]
    if status == "unavailable":
        raise MediaEvidenceUnavailable(str(bundle["detail"]))
    if (
        status not in {"ready", "not_required", "invalid"}
        or type(bundle["images"]) is not list
    ):
        raise MediaEvidenceUnavailable("invalid_visual_status")
    if status != "ready":
        if bundle["images"]:
            raise MediaEvidenceUnavailable("unexpected_visual_payload")
        return bundle
    if not 1 <= len(bundle["images"]) <= MAX_MEDIA_ITEMS:
        raise MediaEvidenceUnavailable("visual_item_limit")
    size = 0
    for index, image in enumerate(bundle["images"], 1):
        if type(image) is not dict or set(image) != {
            "media_id",
            "page",
            "mime",
            "digest",
            "width",
            "height",
            "data_url",
        }:
            raise MediaEvidenceUnavailable("invalid_visual_item")
        if (
            image["page"] != index
            or type(image["page"]) is not int
            or image["media_id"] != f"{document_id}:page:{index}"
        ):
            raise MediaEvidenceUnavailable("visual_page_binding_mismatch")
        prefix = "data:" + str(image["mime"]) + ";base64,"
        if (
            image["mime"] not in {"image/png", "image/jpeg"}
            or type(image["data_url"]) is not str
            or not image["data_url"].startswith(prefix)
        ):
            raise MediaEvidenceUnavailable("visual_external_url_or_mime_denied")
        try:
            content = base64.b64decode(image["data_url"][len(prefix) :], validate=True)
            mime, width, height = image_info(content)
        except (ValueError, TypeError) as error:
            raise MediaEvidenceUnavailable("visual_bytes_unverifiable") from error
        if (
            mime != image["mime"]
            or width != image["width"]
            or height != image["height"]
            or image["digest"] != "sha256:" + sha256(content).hexdigest()
        ):
            raise MediaEvidenceUnavailable(
                "visual_payload_digest_or_dimensions_mismatch"
            )
        size += len(content)
    if not bundle["renderer"] and (
        len(bundle["images"]) != 1 or bundle["images"][0]["digest"] != document_digest
    ):
        raise MediaEvidenceUnavailable("visual_original_image_digest_mismatch")
    if size > MAX_MEDIA_BYTES:
        raise MediaEvidenceUnavailable("visual_total_byte_limit")
    return bundle


def visual_summary(bundle):
    return {
        **bundle,
        "images": [
            {key: value for key, value in image.items() if key != "data_url"}
            for image in bundle["images"]
        ],
    }


def _pdf_render_worker(args):
    import resource

    renderer, source, prefix, pages = args
    count = int(pages)
    if not 1 <= count <= MAX_MEDIA_ITEMS:
        raise SystemExit("invalid page limit")
    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_IMAGE_BYTES, MAX_IMAGE_BYTES))
    os.execv(
        renderer,
        [renderer, "-f", "1", "-l", str(count), "-r", "144", "-png", source, prefix],
    )


if __name__ == "__main__":
    if len(sys.argv) != 6 or sys.argv[1] != "--pdf-render":
        raise SystemExit("Use the controller-owned file media API")
    _pdf_render_worker(sys.argv[2:])
