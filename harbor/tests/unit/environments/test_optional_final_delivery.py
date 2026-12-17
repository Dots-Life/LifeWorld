import pytest

from harbor.environments.lifeworld.verifier import LifeWorldTaskVerifier
from harbor.trial.agent_final_message import (
    AGENT_FINAL_MESSAGE_FILENAME,
    deliver_agent_final_message,
)
from tests.unit.environments.test_lifeworld_record_cardinality import inputs


@pytest.mark.parametrize(
    "case,required,valid,points",
    [
        ("absent", False, True, 0),
        ("absent", True, False, None),
        ("valid", False, True, 1),
        ("malformed", False, False, None),
        ("duplicate", False, False, None),
        ("symlink", False, False, None),
        ("directory", False, False, None),
    ],
)
def test_optional_missing_delivery_scores_without_weakening_present_channel(
    tmp_path, case, required, valid, points
):
    evaluation, evidence = inputs(1)
    truth = {"id": "final", "truth_ref": "artifacts.final_text", "required": required}
    if required:
        truth["on_missing"] = {
            "status": "EVIDENCE_FAULTED",
            "code": "final_missing",
            "owner": "evidence",
            "phase": "truth_extraction",
            "message": "Final delivery is required.",
            "retryable": False,
        }
    evaluation["truths"] = [truth]
    evaluation["components"][0]["items"][0]["condition"] = {
        "op": "ne",
        "args": [{"truth": "final"}, {"literal": None}],
    }
    path = tmp_path / AGENT_FINAL_MESSAGE_FILENAME
    if case in {"valid", "duplicate"}:
        deliver_agent_final_message(path, "已核对真实签收。")
        if case == "duplicate":
            path.write_text(path.read_text() * 2)
    elif case == "malformed":
        path.write_text("invalid-json\n")
    elif case == "symlink":
        path.symlink_to(tmp_path / "missing-target")
    elif case == "directory":
        path.mkdir()
    # A successful-looking transcript must never substitute for the channel.
    (tmp_path / "trajectory.json").write_text('{"message":"已全部签收"}')
    rewards, card = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "native.jsonl",
    ).evaluate()
    assert card["valid"] is valid
    if valid:
        assert rewards["lifeworld_score"] == points and card["failures"] == []
    else:
        assert rewards is None and card["status"] == "EVALUATOR_FAULTED"
