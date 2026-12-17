"""The pinned SDK must deserialize the same native tool types after restart."""

import os
from pathlib import Path
import subprocess

import pytest


def test_question_observation_survives_a_fresh_native_process(tmp_path):
    python = os.environ.get("HARBOR_CUA_TEST_OPENHANDS_PYTHON")
    if not python:
        pytest.skip("requires the pinned OpenHands SDK interpreter")
    env = {
        **os.environ,
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "OPENHANDS_SUPPRESS_BANNER": "1",
    }
    if site := env.get("HARBOR_CUA_TEST_OPENHANDS_SITE"):
        env["PYTHONPATH"] = site
    client = Path(__file__).parents[1] / "src/harbor_cua/openhands_sdk_client.py"
    script = """
import runpy, sys
from pathlib import Path
from openhands.sdk.tool import Observation
client = runpy.run_path(sys.argv[1])["Client"]()
client.question_tools()
types = sys.modules["harbor_openhands_questions"]
path = Path(sys.argv[2])
if sys.argv[3] == "create":
    path.write_text(types.QuestionObservation.from_text("original user reply").model_dump_json())
else:
    value = Observation.model_validate_json(path.read_text())
    assert type(value) is types.QuestionObservation
    assert "original user reply" in value.model_dump_json()
"""
    for mode in ("create", "resume"):
        subprocess.run(
            [
                python,
                "-c",
                script,
                str(client),
                str(tmp_path / "observation.json"),
                mode,
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
