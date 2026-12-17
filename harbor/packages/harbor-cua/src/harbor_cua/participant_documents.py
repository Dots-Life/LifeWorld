"""Bounded rendering of authorized observation documents, without network I/O."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree

from harbor.environments.lifeworld.document_media import (
    MAX_IMAGE_BYTES,
    MAX_MEDIA_BYTES,
    PDF_RENDER_TIMEOUT,
    build_visual_evidence,
    image_info,
)
from harbor_cua.participant_files import ParticipantFileEvidenceUnavailable


def pdf_images(raw, filename):
    if not raw.startswith(b"%PDF-") or len(raw) > MAX_MEDIA_BYTES:
        raise ParticipantFileEvidenceUnavailable("invalid_observation_pdf_bytes")
    checksum = sha256(raw).hexdigest()
    record = {
        "document_id": "observation:" + checksum,
        "digest": "sha256:" + checksum,
        "owner_id": "current-participant-observation",
        "app_id": "authorized-package-query",
        "display_name": filename,
        "mime": "application/pdf",
    }
    bundle = build_visual_evidence(raw, record, {})
    if bundle["status"] != "ready":
        raise ParticipantFileEvidenceUnavailable("observation_pdf_" + bundle["detail"])
    return [
        {
            "type": "base64",
            "media_type": image["mime"],
            "data": image["data_url"].split(",", 1)[1],
        }
        for image in bundle["images"]
    ]


def validate_svg(text):
    # Rendering may never resolve a DTD, filesystem path, URL or stylesheet.
    # Preserve the original source; do not sanitize by silently dropping nodes.
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b|<\?xml-stylesheet\b", text, re.I):
        raise ParticipantFileEvidenceUnavailable("observation_svg_external_resource")
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError as error:
        raise ParticipantFileEvidenceUnavailable(
            "invalid_observation_svg_bytes"
        ) from error
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        raise ParticipantFileEvidenceUnavailable("invalid_observation_svg_root")
    for node in root.iter():
        name = node.tag.rsplit("}", 1)[-1]
        if name.lower() in {"script", "foreignobject"}:
            raise ParticipantFileEvidenceUnavailable("observation_svg_active_content")
        for key, value in node.attrib.items():
            local = key.rsplit("}", 1)[-1].lower()
            if local.startswith("on") or local == "base":
                raise ParticipantFileEvidenceUnavailable(
                    "observation_svg_active_content"
                )
            if local in {"href", "src"} and not re.fullmatch(
                r"#[A-Za-z_][\w.:-]*", value
            ):
                raise ParticipantFileEvidenceUnavailable(
                    "observation_svg_external_resource"
                )
        css = " ".join([node.text or "", *node.attrib.values()])
        if "@import" in css.lower() or "\\" in css:
            raise ParticipantFileEvidenceUnavailable(
                "observation_svg_external_resource"
            )
        for target in re.findall(r"url\s*\((.*?)\)", css, re.I | re.S):
            if not re.fullmatch(r"#[A-Za-z_][\w.:-]*", target.strip().strip("\"'")):
                raise ParticipantFileEvidenceUnavailable(
                    "observation_svg_external_resource"
                )


def svg_image(raw):
    import base64

    renderer = shutil.which("rsvg-convert")
    if renderer is None:
        raise ParticipantFileEvidenceUnavailable("observation_svg_renderer_unavailable")
    try:
        with tempfile.TemporaryDirectory(prefix="participant-svg-") as directory:
            root = Path(directory)
            source, output = root / "source.svg", root / "page.png"
            source.write_bytes(raw)
            result = subprocess.run(
                [sys.executable, "-m", __name__, renderer, str(source), str(output)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=PDF_RENDER_TIMEOUT,
                check=False,
            )
            if (
                result.returncode
                or not output.is_file()
                or output.stat().st_size > MAX_IMAGE_BYTES
            ):
                raise ValueError("render failed or exceeded limits")
            image = output.read_bytes()
            mime, _, _ = image_info(image)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise ParticipantFileEvidenceUnavailable(
            "observation_svg_render_failed_or_limited"
        ) from error
    return {
        "type": "base64",
        "media_type": mime,
        "data": base64.b64encode(image).decode(),
    }


def _render_worker(renderer, source, output):
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_IMAGE_BYTES, MAX_IMAGE_BYTES))
    os.execv(renderer, [renderer, "--format=png", "--output", output, source])


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Use the participant document renderer")
    _render_worker(*sys.argv[1:])
