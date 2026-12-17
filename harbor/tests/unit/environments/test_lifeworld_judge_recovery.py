"""Read-only rubric checkpoints retain only validated, exactly owned results."""

from copy import deepcopy
import json

import pytest

from harbor.environments.lifeworld.judge_recovery import (
    CheckpointedJudge,
    finish_scoring,
    pending_scoring,
    prepare_scoring,
)
from harbor.models.trial.outcome import EvidenceFaultError


ITEM = {
    "task_id": "case",
    "component": {"id": "facts"},
    "id": "quality",
    "evidence_truths": ["document"],
    "rubric": [{"id": f"r{i}", "max_points": 1} for i in range(6)],
}


class Judge:
    protocol = "openai"
    model = "fixture"

    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def judge(self, *, item, evidence):
        self.calls.append([c["id"] for c in item["rubric"]])
        if len(self.calls) == self.fail_on:
            raise TimeoutError("owned deadline")
        return {
            "criteria": [
                {
                    "id": c["id"],
                    "score": 1,
                    "reason": "verified",
                    "evidence_refs": ["document"],
                }
                for c in item["rubric"]
            ],
            "overall_reason": "verified",
            "audit": {"request": len(self.calls)},
        }


def test_cold_checkpoint_resumes_only_unfinished_rubric_groups(tmp_path):
    first = Judge(fail_on=2)
    with pytest.raises(TimeoutError):
        CheckpointedJudge(first, tmp_path, "source-digest").judge(
            item=ITEM, evidence={"document": "frozen"}
        )
    assert first.calls == [["r0", "r1", "r2", "r3"], ["r4", "r5"]]
    second = Judge()
    result = CheckpointedJudge(second, tmp_path, "source-digest").judge(
        item=ITEM, evidence={"document": "frozen"}
    )
    assert second.calls == [["r4", "r5"]]
    assert [c["id"] for c in result["criteria"]] == [f"r{i}" for i in range(6)]
    final = Judge()
    assert (
        CheckpointedJudge(final, tmp_path, "source-digest").judge(
            item=ITEM, evidence={"document": "frozen"}
        )["criteria"]
        == result["criteria"]
    )
    assert final.calls == []


@pytest.mark.parametrize("changed", ["evidence", "rubric", "identity"])
def test_checkpoint_rejects_changed_scoring_inputs(tmp_path, changed):
    CheckpointedJudge(Judge(), tmp_path, "source").judge(
        item=ITEM, evidence={"document": "frozen"}
    )
    item, evidence, identity = deepcopy(ITEM), {"document": "frozen"}, "source"
    if changed == "evidence":
        evidence["document"] = "changed"
    elif changed == "rubric":
        item["rubric"][0]["max_points"] = 2
    else:
        identity = "other-source"
    judge = Judge()
    with pytest.raises(EvidenceFaultError):
        CheckpointedJudge(judge, tmp_path, identity).judge(item=item, evidence=evidence)
    assert judge.calls == []


def test_scoring_journal_excludes_credentials_and_preserves_owner(
    tmp_path, monkeypatch
):
    state = tmp_path / "gateway"
    state.mkdir()
    (state / "models.json").write_text(json.dumps([{"model_name": "fixture"}]))
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(state))
    trial = tmp_path / "trial"
    trial.mkdir()
    evidence = trial / "evidence.json"
    evidence.write_text('{"document":"frozen"}')
    args = dict(
        source=trial,
        trial="owned",
        task={"task_id": "case"},
        evidence_path=evidence,
        instruction="read only",
        service={
            "model": "fixture",
            "api_key": "private-value",
            "auth_token": "private-value",
            "protocol": "openai",
        },
    )
    prepare_scoring(**args)
    assert "private-value" not in (trial / "verifier/judge-input.json").read_text()
    assert pending_scoring(trial, "owned")
    with pytest.raises(ValueError, match="another Trial"):
        pending_scoring(trial, "other")
    finish_scoring(trial, {"failures": [{"code": "judge_deadline"}]})
    assert pending_scoring(trial, "owned")
    finish_scoring(trial, {"failures": []})
    assert not pending_scoring(trial, "owned")
    evidence.write_text('{"document":"changed"}')
    with pytest.raises(EvidenceFaultError):
        prepare_scoring(**args)
    (trial / "archive-manifest.json").write_text("{}")
    with pytest.raises(ValueError, match="archived"):
        prepare_scoring(**args)


def test_judge_binds_new_alias_digest_but_not_mutable_global_revision(
    tmp_path, monkeypatch
):
    from lifeworld.model_service.configuration import model_digest
    from lifeworld.model_service.dump import write_json
    from lifeworld.model_service.registry import (
        append_registry,
        bind_registry,
        initialize_registry,
    )

    state = tmp_path / "gateway"
    state.mkdir()
    original = {
        "model_name": "original",
        "litellm_params": {
            "model": "custom_openai/original",
            "api_key": "os.environ/FIXTURE_KEY",
        },
        "model_info": {"supported_endpoints": ["/v1/chat/completions"]},
    }

    def capability(model):
        return {
            "digest": model_digest(model),
            "protocols": ["openai"],
            "native_pdf": False,
        }

    write_json(state / "models.json", [original])
    write_json(state / "availability.json", {"original": capability(original)})
    root = tmp_path / "registry"
    initialize_registry(root, [original], {"original": capability(original)})
    bind_registry(state, root)
    added = {**original, "model_name": "note"}
    append_registry(root, added, capability(added))
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(state))
    trial = tmp_path / "trial"
    trial.mkdir()
    evidence = trial / "evidence.json"
    evidence.write_text('{"document":"frozen"}')
    args = dict(
        source=trial,
        trial="owned",
        task={"task_id": "case"},
        evidence_path=evidence,
        instruction="read only",
        service={"model": "note", "protocol": "openai"},
    )
    first = prepare_scoring(**args)
    frozen = (trial / "verifier/judge-input.json").read_bytes()
    assert first["model_digest"] == model_digest(added)
    another = {**original, "model_name": "future-model"}
    append_registry(root, another, capability(another))
    assert prepare_scoring(**args) == first
    assert (trial / "verifier/judge-input.json").read_bytes() == frozen
