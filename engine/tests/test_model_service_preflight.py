"""Tests for local model gateway preflight resilience and verifier truth contracts."""

from __future__ import annotations

import asyncio
import json

from lifeworld.model_service import preflight
from lifeworld.verifier.truth_catalog import _LEDGER_VIEWS


def test_preflight_probes_sequentially_per_model_and_retries_429(tmp_path, monkeypatch):
    calls: list[tuple[str, str]] = []

    async def fake_probe(client, url, token, model, endpoint, *, pdf_code=None):
        calls.append((model, endpoint))
        if endpoint == "/v1/messages" and calls.count((model, endpoint)) == 1:
            return {"ok": False, "status_code": 429}
        return {"ok": True, "status_code": 200, "events": 4}

    monkeypatch.setattr(preflight, "probe", fake_probe)
    monkeypatch.setattr(preflight, "PROBE_RETRY_BACKOFF_SECONDS", (0.01, 0.01))

    asyncio.run(
        preflight.inspect_catalog(
            tmp_path,
            "http://127.0.0.1:9999",
            [
                {
                    "model_name": "m1",
                    "litellm_params": {"model": "openai/m1"},
                    "model_info": {
                        "supported_endpoints": ["/v1/chat/completions", "/v1/messages"]
                    },
                }
            ],
        )
    )
    availability = json.loads((tmp_path / "availability.json").read_text())
    assert availability["m1"]["protocols"] == ["openai", "anthropic"]
    assert calls == [
        ("m1", "/v1/chat/completions"),
        ("m1", "/v1/messages"),
        ("m1", "/v1/messages"),
    ]


def test_user_reply_text_registered_in_actor_ledger_views():
    assert _LEDGER_VIEWS["actor_ledger"]["user_reply_text"] == "scalar.text"
