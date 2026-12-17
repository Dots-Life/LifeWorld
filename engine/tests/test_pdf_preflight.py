import base64
import importlib.util
import json
from pathlib import Path

import httpx
import pytest


@pytest.mark.parametrize("returned,ok", [("PDF123", True), ("unknown", False)])
@pytest.mark.asyncio
async def test_preflight_requires_code_from_nested_document(returned, ok):
    path = (
        Path(__file__).resolve().parents[1]
        / "harbor/scripts/preflight_model_catalog.py"
    )
    spec = importlib.util.spec_from_file_location("preflight_pdf", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def respond(request):
        body = json.loads(request.content)
        document = body["messages"][-1]["content"][0]["content"][0]
        assert document["type"] == "document"
        assert base64.b64decode(document["source"]["data"]).startswith(b"%PDF-")
        # The expected answer is only inside the PDF bytes, not the prompt.
        assert "PDF123" not in json.dumps(body)
        events = [
            {"type": "content_block_start", "content_block": {"type": "tool_use"}},
            {
                "type": "content_block_delta",
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps({"value": returned}),
                },
            },
            {"type": "message_stop"},
        ]
        return httpx.Response(
            200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await module.probe(
            client,
            "http://service",
            "fixture",
            "model",
            "/v1/messages",
            pdf_code="PDF123",
        )
    assert result["ok"] is ok
