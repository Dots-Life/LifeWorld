from copy import deepcopy

import pytest

from harbor.environments.lifeworld.model_delivery import (
    audit_delivery,
    delivery_receipt,
)


def test_controller_cancellation_requires_same_principal_state_and_causal_window():
    termination = {
        "requested_at": 20,
        "controller_joined_at": 30,
        "reason": "runtime_health_failed",
    }
    original = {
        "request_id": "a",
        "principal": "agent",
        "state": "cancelled",
        "delivery": "cancelled",
        "error": {"category": "client_cancelled"},
        "started_at": 10,
        "finished_at": 22,
        "request_sha256": "x",
    }
    for changes in (
        {"principal": "actor:default"},
        {"state": "error"},
        {"finished_at": 19},
        {"started_at": 31},
        {"error": {"category": "upstream_error"}},
    ):
        row = original | changes
        assert audit_delivery([row], controller_termination=termination)[
            "unresolved"
        ] == [row]
    assert audit_delivery([original])["unresolved"] == [original]
    result = audit_delivery([original], controller_termination=termination)
    assert result["unresolved"] == [] and result["controller_cancellations"] == [
        original
    ]


def test_unrelated_success_does_not_discharge_failed_request():
    failed = {
        "request_id": "a",
        "principal": "agent",
        "state": "error",
        "started_at": 1,
        "finished_at": 2,
        "request_sha256": "original",
    }
    success = failed | {
        "request_id": "b",
        "state": "success",
        "started_at": 3,
        "finished_at": 4,
        "request_sha256": "different",
    }
    assert audit_delivery([failed, success])["unresolved"] == [failed]


def test_judge_cancellation_uses_exact_controller_call_before_headers():
    row = {
        "request_id": "server-owned-id",
        "controller_call_id": "owned-call",
        "principal": "judge",
        "model": "fixture",
        "state": "cancelled",
        "delivery": "cancelled",
        "error": {"category": "client_cancelled"},
        "started_at": 10,
        "finished_at": 22,
        "request_sha256": "original",
    }
    receipt = {
        "request_id": "",
        "controller_call_id": "owned-call",
        "model": "fixture",
        "requested_at": 20,
        "controller_joined_at": 30,
    }
    assert audit_delivery([row], judge_terminations=[receipt])[
        "controller_cancellations"
    ] == [row]
    for changes in (
        {"controller_call_id": "other"},
        {"model": "other"},
        {"request_id": "different-server-id"},
        {"requested_at": 23},
        {"controller_joined_at": 9},
    ):
        assert audit_delivery([row], judge_terminations=[receipt | changes])[
            "unresolved"
        ] == [row]
    assert audit_delivery([row | {"principal": "agent"}], judge_terminations=[receipt])[
        "unresolved"
    ]
    with pytest.raises(ValueError, match="multiple model requests"):
        audit_delivery(
            [row, row | {"request_id": "server-id-2"}], judge_terminations=[receipt]
        )


def test_provider_validation_rejection_is_definite_not_an_unknown_delivery():
    rejected = {
        "request_id": "malformed-probe",
        "principal": "agent",
        "state": "failure",
        "started_at": 1,
        "finished_at": 2,
        "request_sha256": "probe",
        "error": {"type": "BadRequestError", "status_code": 400},
    }
    audit = audit_delivery([rejected])
    assert audit["unresolved"] == []
    assert audit["rejected"] == [rejected]


def test_server_and_transport_failures_still_require_recovery():
    for error in (
        {"type": "InternalServerError", "status_code": 500},
        {"type": "RateLimitError", "status_code": 429},
        {"type": "TransportError"},
    ):
        failed = {
            "request_id": "failed",
            "principal": "agent",
            "state": "failure",
            "started_at": 1,
            "finished_at": 2,
            "request_sha256": "request",
            "error": error,
        }
        assert audit_delivery([failed])["unresolved"] == [failed]


def output_rejection_record(
    principal="agent", code="undeclared_function", mode="stream"
):
    identity = {
        "request_id": "request",
        "trial": "trial",
        "principal": principal,
        "model": "model",
    }
    namespace = "desktop" if code == "unexpected_namespace" else None
    error = {
        "type": "ModelOutputToolError",
        "category": "model_output_tool_rejection",
        "code": code,
        "stage": "namespace",
        "name": "invented",
        "namespace": namespace,
    }
    item = {"type": "function_call", "name": "invented", "arguments": "{}"}
    if namespace:
        item["namespace"] = namespace
    output = (
        {"type": "response.output_item.added", "item": item}
        if mode == "stream"
        else {"object": "response", "output": [item]}
    )
    event = {
        **identity,
        "kind": "model_output_rejected",
        "response_mode": mode,
        "error": error,
        "provider_output": output,
        "mapping": {"declared_provider_names": ["inspect"], "provider_aliases": {}},
    }
    return {
        **identity,
        "raw": {},
        "started_at": 1,
        "finished_at": 2,
        "state": "failure",
        "delivery": "failed" if mode == "stream" else None,
        "terminal": False if mode == "stream" else None,
        "error": error,
        "model_output_rejection": event,
        "events": [event],
        "provider_attempts": [
            {
                "request": {
                    "tools": [{"type": "function", "function": {"name": "inspect"}}]
                }
            }
        ],
    }


@pytest.mark.parametrize("code", ["undeclared_function", "unexpected_namespace"])
@pytest.mark.parametrize("mode", ["stream", "non_stream"])
def test_proven_agent_output_rejection_is_recorded_without_infrastructure_failure(
    code, mode
):
    record = output_rejection_record(code=code, mode=mode)
    before = deepcopy(record)
    receipt = delivery_receipt(record)
    audit = audit_delivery([receipt])
    assert record == before and receipt["state"] == "failure"
    assert audit["unresolved"] == []
    assert audit["model_output_rejections"] == [receipt]
    assert "provider_output" not in receipt["model_output_rejection"]


@pytest.mark.parametrize("principal", ["actor:person", "judge"])
def test_non_agent_output_rejection_remains_infrastructure_failure(principal):
    receipt = delivery_receipt(output_rejection_record(principal=principal))
    audit = audit_delivery([receipt])
    assert audit["unresolved"] == [receipt]
    assert audit["model_output_rejections"] == []


@pytest.mark.parametrize(
    "damage",
    [
        "missing_event",
        "wrong_output",
        "wrong_mapping",
        "wrong_identity",
        "storage_error",
        "generic_namespace",
        "missing_proof",
        "declared_name",
    ],
)
def test_labels_without_bound_output_evidence_never_discharge_failure(damage):
    record = output_rejection_record()
    event = record["model_output_rejection"]
    if damage == "missing_event":
        record["events"] = []
    elif damage == "wrong_output":
        event["provider_output"]["item"]["name"] = "different"
    elif damage == "wrong_mapping":
        event["mapping"]["declared_provider_names"] = []
    elif damage == "wrong_identity":
        event["request_id"] = "another"
    elif damage == "storage_error":
        record["error"] = {"category": "evidence_write_failed"}
    elif damage == "generic_namespace":
        record["error"] = {
            "type": "NamespaceProtocolError",
            "category": "namespace_protocol_error",
            "stage": "namespace",
        }
    elif damage == "declared_name":
        event["provider_output"]["item"]["name"] = "inspect"
        record["error"]["name"] = "inspect"
    receipt = delivery_receipt(record)
    if damage == "missing_proof":
        receipt.pop("model_output_rejection")
    audit = audit_delivery([receipt])
    assert audit["unresolved"] == [receipt]
    assert audit["model_output_rejections"] == []


def test_actor_controller_cancellation_requires_owned_model_and_time_window():
    termination = {
        "principal": "actor:default",
        "model": "model",
        "requested_at": 20,
        "controller_joined_at": 30,
    }
    row = {
        "request_id": "actor-call",
        "principal": "actor:default",
        "model": "model",
        "state": "cancelled",
        "delivery": "cancelled",
        "error": {"category": "client_cancelled"},
        "started_at": 10,
        "finished_at": 22,
        "request_sha256": "same",
    }
    assert audit_delivery([row], participant_terminations=[termination])[
        "controller_cancellations"
    ] == [row]
    for changed in (
        {"principal": "actor:other"},
        {"model": "other"},
        {"finished_at": 19},
        {"started_at": 31},
        {"state": "pending"},
        {"error": {"category": "upstream_error"}},
    ):
        rejected = row | changed
        assert audit_delivery([rejected], participant_terminations=[termination])[
            "unresolved"
        ] == [rejected]


def _failed(principal="agent", state="failure", sha="request", started=1, finished=2):
    return {
        "request_id": f"{principal}-{started}",
        "principal": principal,
        "state": state,
        "started_at": started,
        "finished_at": finished,
        "request_sha256": sha,
        "error": {"type": "InternalServerError", "status_code": 500},
    }


def test_unanswered_agent_failure_is_settled_by_world_deadline():
    """R191: a world deadline with upstream 500s became MODEL_SERVICE_FAULTED and reran."""
    rows = [_failed(started=1), _failed(started=1800), _failed(started=3600)]
    audit = audit_delivery(rows, agent_timed_out=True)
    assert audit["unresolved"] == []
    assert [row["settled_by"] for row in audit["deadline_cancellations"]] == ["agent_budget_ended"] * 3


def test_without_a_budget_ending_the_same_failures_still_require_recovery():
    rows = [_failed(started=1)]
    assert audit_delivery(rows, agent_timed_out=False)["unresolved"] == rows


def test_deadline_never_excuses_judge_or_actor_failures():
    rows = [_failed(principal="judge"), _failed(principal="actor:npc")]
    assert audit_delivery(rows, agent_timed_out=True)["unresolved"] == rows


def test_recovered_agent_failure_stays_recovered_after_deadline():
    later = {**_failed(started=5, finished=6), "state": "success", "request_id": "ok"}
    audit = audit_delivery([_failed(), later], agent_timed_out=True)
    assert audit["recovered"][0]["recovered_by_request_id"] == "ok"
    assert audit["deadline_cancellations"] == []


def test_client_resend_during_hung_upstream_recovers_the_original():
    """R191 r041/attempt-005: resend at +252 s succeeded; original 500'd at +1090 s."""
    failed = _failed(started=0, finished=1090)
    resend = {**_failed(started=252, finished=304), "state": "success", "request_id": "resend"}
    audit = audit_delivery([failed, resend])
    assert audit["unresolved"] == []
    assert audit["recovered"][0]["recovered_by_request_id"] == "resend"
    assert audit["recovered"][0]["proof"] == "identical_request_delivered_by_client_resend"


def test_success_before_the_failed_request_started_never_recovers_it():
    earlier = {**_failed(started=0, finished=5), "state": "success", "request_id": "earlier"}
    failed = _failed(started=10, finished=20)
    assert audit_delivery([earlier, failed])["unresolved"] == [failed]


def test_different_input_never_recovers_a_failed_request():
    failed = _failed(started=0, finished=1090)
    other = {**_failed(started=252, finished=304, sha="other"), "state": "success"}
    assert audit_delivery([failed, other])["unresolved"] == [failed]


def test_transport_failure_is_not_settled_by_the_deadline():
    row = {**_failed(), "error": {"type": "ConnectionError"}}
    assert audit_delivery([row], agent_timed_out=True)["unresolved"] == [row]
