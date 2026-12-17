from copy import deepcopy

import pytest

from harbor.environments.lifeworld.component_failures import (
    component_execution_failures,
)
from harbor.environments.lifeworld.verifier import LifeWorldTaskVerifier
from harbor.models.trial.outcome import ClassifiedTrialError
from tests.unit.environments.test_lifeworld_record_cardinality import inputs
from tests.unit.environments.test_lifeworld_runtime_health import environment


def incident(recovered):
    return {
        "failure_count": 1,
        "active_count": 0 if recovered else 1,
        "failures": [
            {
                "kind": "service",
                "instance_id": "restaurant",
                "incident_id": "fault-1",
                "code": "package_worker_failure",
                "message": "Worker exited",
                "world_time_sec": 10,
                "recovered_at_sec": 20 if recovered else None,
            }
        ],
    }


@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize("kind", ["service", "app", "renderer"])
async def test_package_fault_has_same_owner_in_live_health_and_scoring(
    tmp_path, recovered, kind
):
    components = incident(recovered)
    components["failures"][0]["kind"] = kind
    env = environment(
        {"ok": False, "incident": None, "actors": None, "components": components}
    )
    with pytest.raises(ClassifiedTrialError) as raised:
        await env._require_world_runtime()
    assert raised.value.failure.owner == "package_runtime"
    evaluation, evidence = inputs(1)
    evidence["components"] = components
    reward, card = LifeWorldTaskVerifier(
        task_id="one-order",
        evaluation=evaluation,
        evidence=evidence,
        agent_dir=tmp_path,
        native_input_path=tmp_path / "native.jsonl",
    ).evaluate()
    assert reward is None
    assert card["status"] == "WORLD_ENGINE_FAULTED"
    assert card["failures"][0]["owner"] == "package_runtime"


@pytest.mark.parametrize(
    "changed", ["missing", "count", "recovery", "active", "duplicate"]
)
def test_invalid_component_history_cannot_produce_a_healthy_result(changed):
    value = deepcopy(incident(False))
    if changed == "missing":
        value = None
    elif changed == "count":
        value["failure_count"] = 0
    elif changed == "recovery":
        value["failures"][0]["recovered_at_sec"] = 1
    elif changed == "active":
        value["active_count"] = 0
    else:
        value["failures"] *= 2
        value["failure_count"] = value["active_count"] = 2
    assert (
        component_execution_failures(value)[0].code
        == "component_failure_evidence_invalid"
    )
