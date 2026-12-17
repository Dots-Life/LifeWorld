"""Private Actor errors keep their model owner through transport and scoring."""

import json
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.verifier import (
    LifeWorldTaskVerifier,
    TypedTruthResolver,
)
from harbor.models.trial.outcome import ModelServiceFaultError
from tests.unit.environments.test_lifeworld_engine_runtime import _runtime
from tests.unit.environments.test_lifeworld_record_cardinality import inputs


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/ask_user", "/agent-progress"])
async def test_privileged_model_failure_does_not_become_world_fault(tmp_path, path):
    runtime = _runtime(tmp_path)
    payload = {
        "error": "actor model timeout",
        "failure": {
            "status": "MODEL_SERVICE_FAULTED",
            "owner": "model_service",
            "phase": "actor_inference",
            "code": "actor_model_transport_error",
            "message": "actor model timeout",
        },
    }
    runtime._exec_engine_command = AsyncMock(
        return_value=(json.dumps(payload), "curl: 502", 22)
    )
    with pytest.raises(ModelServiceFaultError) as raised:
        await runtime.request_privileged(
            "POST", path, {"message": "confirm", "request_id": "native-1"}
        )
    assert raised.value.failure.owner == "model_service"
    assert raised.value.failure.phase == "model_inference"
    runtime._exec_engine_command.assert_awaited_once()


@pytest.mark.parametrize("policy_count", [0, 1])
def test_scorecard_keeps_model_failure_and_explicit_policy_failure_truth(
    tmp_path, policy_count
):
    evaluation, evidence = inputs(1)
    evidence["actors"] = {
        "failure_count": policy_count + 1,
        "model_service_failure_count": 1,
        "failures": [],
    }
    evaluation["truths"].extend(
        [
            {
                "id": "all_actor_failures",
                "truth_ref": "actors.failure_count",
                "required": False,
            },
            {
                "id": "actor_policy_failures",
                "truth_ref": "actors.policy_failure_count",
                "required": False,
            },
        ]
    )
    evaluation["rules"] = [
        {
            "id": "policy_failed",
            "when": {
                "op": "gt",
                "args": [{"truth": "actor_policy_failures"}, {"literal": 0}],
            },
            "effect": {
                "type": "fault",
                "failure": {
                    "status": "WORLD_ENGINE_FAULTED",
                    "code": "actor_policy_failed",
                    "owner": "world_engine",
                    "phase": "actor_inference",
                    "message": "Actor policy failed",
                    "retryable": False,
                },
            },
        }
    ]
    resolver = TypedTruthResolver(evidence, tmp_path, tmp_path / "native.jsonl")
    assert resolver.resolve("actors.failure_count")[0] == policy_count + 1
    assert resolver.resolve("actors.policy_failure_count")[0] == policy_count
    rewards, card = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "native.jsonl",
    ).evaluate()
    assert rewards is None
    assert "all_actor_failures" in card["truth"], card["failures"]
    assert card["truth"]["all_actor_failures"] == policy_count + 1
    assert card["truth"]["actor_policy_failures"] == policy_count
    assert card["status"] == (
        "WORLD_ENGINE_FAULTED" if policy_count else "MODEL_SERVICE_FAULTED"
    )
    assert {failure["owner"] for failure in card["failures"]} == (
        {"model_service", "world_engine"} if policy_count else {"model_service"}
    )


def test_policy_failure_invalidates_score_without_a_task_authored_fault_rule(tmp_path):
    evaluation, evidence = inputs(1)
    evidence["actors"] = {
        "failure_count": 1,
        "model_service_failure_count": 0,
        "failures": [
            {
                "error_code": "actor_policy_failed",
                "message": "missing business_actions",
                "trigger": "timer:1800",
            }
        ],
    }
    rewards, card = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "native.jsonl",
    ).evaluate()
    assert rewards is None and not card["valid"]
    assert card["status"] == "WORLD_ENGINE_FAULTED"
    assert card["failures"][0]["code"] == "actor_policy_failed"
    assert "timer:1800" in card["failures"][0]["message"]


def test_grounded_publication_fault_invalidates_score_without_task_rule(tmp_path):
    evaluation, evidence = inputs(1)
    evidence["actors"] = {
        "failure_count": 1,
        "model_service_failure_count": 0,
        "failures": [
            {
                "owner": "actor_integrity",
                "message": "Unverified claim",
                "trigger": "ask-1",
            }
        ],
    }
    rewards, card = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "native.jsonl",
    ).evaluate()
    assert rewards is None and not card["valid"]
    assert card["status"] == "WORLD_ENGINE_FAULTED"
    assert card["failures"][0]["code"] == "actor_publication_integrity"
    assert card["failures"][0]["phase"] == "actor_publication"
