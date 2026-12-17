"""The App MCP product surface: one product per connection, nothing beside it.

A terminal trial reaches the same applications a graphical trial does, through
the same operations -- the difference is only that it calls them instead of
clicking them. These tests hold that surface to the boundaries the graphical one
gets for free from the browser: a connection to one product's domain can see and
operate that product, and has no way to discover the engine behind it.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# Deliberately unusual ports: a stray engine from another test run answering here
# would make these assertions meaningless.
PUBLIC_PORT = 18871
PRIVILEGED_PORT = 18872
BASE = f"http://127.0.0.1:{PUBLIC_PORT}"


def _get(path: str, host: str) -> tuple[int, dict | None]:
    request = urllib.request.Request(BASE + path, headers={"Host": host})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, None


def _post(path: str, host: str, payload: dict) -> tuple[int, dict | None]:
    request = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Host": host, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_the_product_surface_carries_no_engine_terminology():
    """The agent reads tool names and descriptions as product text.

    A tool called "kernel_advance" would tell the agent it is inside an
    evaluation, and a benchmark that announces itself is measuring something
    else. This is a regression guard: the tools are generated from each App's
    declared operations, so a careless operation name reaches the agent with
    nothing in between.
    """
    from scripts.lint_app_mcp_surface import audit

    assert audit() == []


def test_business_revision_is_allowed_but_engine_revision_is_not():
    from scripts.lint_app_mcp_surface import _findings

    assert _findings("shop", "accept_quote", "input field", "offer_revision") == []
    assert _findings("shop", "accept_quote", "input field", "engine_revision")
