"""A service Actor's business_action payload must survive Task compilation.

`{"$ref": "input.<field>"}` inside a business_action payload names the
argument the model supplies at call time. It is bound per call by
lifeworld/actors/business_actions.py against {"input", "actor"}.

The Task compiler separately resolves the whole task value against assembly
references, where `$ref` means an exported instance value. Both dialects use
the same token in one document, so the compiler holds these payloads aside
across that pass. Without that, no Task could ever declare a business_action.
"""

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.authoring.expressions import resolve as actor_resolve
from lifeworld.composition.values import References, resolve as assembly_resolve
from lifeworld.task_package.compiler import (
    _detach_business_action_payloads,
    _reattach_business_action_payloads,
)


PAYLOAD = {
    "application_id": {"$ref": "input.application_id"},
    "decision": {"$ref": "input.decision"},
}


def _task(*payloads):
    return {
        "actors": {
            "instances": [
                {
                    "actor_id": f"actor:worker-{index}",
                    "config": {
                        "scenario": {
                            "business_actions": [
                                {"id": f"act-{index}", "payload": payload}
                            ]
                        }
                    },
                }
                for index, payload in enumerate(payloads)
            ]
        }
    }


def _references():
    references = References()
    references.add("persona.current", "identity", "chen_xiaowei")
    return references


def test_assembly_resolution_alone_rejects_a_runtime_reference():
    """Pins why the detach exists: the two dialects share one token."""
    with pytest.raises(AppPackageError, match="unknown assembly reference"):
        assembly_resolve(_task(PAYLOAD), _references())


def test_payload_survives_assembly_resolution_unchanged():
    task = _task(PAYLOAD)
    task, deferred = _detach_business_action_payloads(task)
    assert "payload" not in task["actors"]["instances"][0]["config"]["scenario"][
        "business_actions"
    ][0]
    task = assembly_resolve(task, _references())
    _reattach_business_action_payloads(task, deferred)
    action = task["actors"]["instances"][0]["config"]["scenario"]["business_actions"][0]
    assert action["payload"] == PAYLOAD


def test_each_instance_keeps_its_own_payload():
    """Payloads are keyed by instance, not by action index alone."""
    other = {"case_ref": {"$ref": "input.case_ref"}}
    task, deferred = _detach_business_action_payloads(_task(PAYLOAD, other))
    task = assembly_resolve(task, _references())
    _reattach_business_action_payloads(task, deferred)
    instances = task["actors"]["instances"]
    assert instances[0]["config"]["scenario"]["business_actions"][0]["payload"] == PAYLOAD
    assert instances[1]["config"]["scenario"]["business_actions"][0]["payload"] == other


def test_reattach_reports_a_lost_payload_instead_of_silently_dropping_it():
    task, deferred = _detach_business_action_payloads(_task(PAYLOAD))
    task["actors"]["instances"] = []
    with pytest.raises(AppPackageError, match="were lost"):
        _reattach_business_action_payloads(task, deferred)


def test_detached_payload_still_binds_at_runtime():
    """The held-aside value is exactly what the Actor runtime consumes."""
    _task_value, deferred = _detach_business_action_payloads(_task(PAYLOAD))
    payload = next(iter(deferred.values()))
    bound = actor_resolve(
        payload,
        {
            "input": {"application_id": "visa-1", "decision": "pass"},
            "actor": {"id": "actor:visa-advisor", "organization_ref": "organization:x"},
        },
        path="probe",
    )
    assert bound == {"application_id": "visa-1", "decision": "pass"}


def test_tasks_without_business_actions_are_untouched():
    task = {"actors": {"instances": [{"config": {"scenario": {}}}]}}
    result, deferred = _detach_business_action_payloads(task)
    assert deferred == {}
    assert result == task
