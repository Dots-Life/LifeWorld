"""The native SDK's real exception classes determine failure ownership."""

import json
import os
from pathlib import Path
import subprocess

import pytest


def test_openhands_failure_preserves_sdk_wrappers_and_typed_causes():
    python = os.environ.get("HARBOR_CUA_TEST_OPENHANDS_PYTHON")
    if not python:
        pytest.skip("requires HARBOR_CUA_TEST_OPENHANDS_PYTHON with the pinned SDK")
    env = {**os.environ, "OPENHANDS_SUPPRESS_BANNER": "1"}
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    if site := os.environ.get("HARBOR_CUA_TEST_OPENHANDS_SITE"):
        env["PYTHONPATH"] = site
    client = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    result = subprocess.run(
        [
            python,
            "-c",
            """
import json, runpy, sys
from uuid import uuid4
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.llm.exceptions import LLMServiceUnavailableError

serialize = runpy.run_path(sys.argv[1])["conversation_failure"]
causes = [
    AttributeError("missing cache_creation_tokens"),
    LLMServiceUnavailableError("upstream failed"),
    RuntimeError("API error 429: upstream failed"),
]
failures = []
for cause in causes:
    wrapped = ConversationRunError(uuid4(), ConversationRunError(uuid4(), cause))
    failures.append(serialize(wrapped))
print(json.dumps(failures))
""",
            str(client),
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    local, api, misleading_text = json.loads(result.stdout)
    assert local["cause"] == {
        "kind": "sdk_runtime",
        "type": "builtins.AttributeError",
        "message": "missing cache_creation_tokens",
    }
    assert api["cause"] == {
        "kind": "model_api",
        "type": "openhands.sdk.llm.exceptions.types.LLMServiceUnavailableError",
        "message": "upstream failed",
    }
    assert misleading_text["cause"]["kind"] == "sdk_runtime"
    assert "Conversation run failed" in local["message"]
