"""A successful renderer exit does not prove the document was rendered fully."""

import importlib
from hashlib import sha256
from io import BytesIO

import pytest
from pypdf import PdfWriter


@pytest.mark.parametrize(
    "module_name",
    ["lifeworld.apps.document_media", "harbor.environments.lifeworld.document_media"],
)
def test_missing_cid_mapping_diagnostic_rejects_false_blank_success(
    module_name, monkeypatch
):
    module = importlib.import_module(module_name)
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    output = BytesIO()
    writer.write(output)
    raw = output.getvalue()
    record = {
        "document_id": "owned",
        "digest": "sha256:" + sha256(raw).hexdigest(),
        "owner_id": "viewer",
        "app_id": "files",
        "mime": "application/pdf",
        "display_name": "document.pdf",
    }
    original = module.subprocess.run

    def incomplete(command, **kwargs):
        result = original(command, **kwargs)
        if "--pdf-render" in command:
            assert result.returncode == 0
            kwargs["stderr"].write(
                b"Syntax Error: Missing language pack for 'Adobe-GB1' mapping\n"
            )
        return result

    monkeypatch.setattr(module.subprocess, "run", incomplete)
    bundle = module.build_visual_evidence(raw, record, {})
    assert bundle["status"] == "unavailable"
    assert bundle["detail"] == "pdf_renderer_incomplete_document"
    assert bundle["images"] == []
