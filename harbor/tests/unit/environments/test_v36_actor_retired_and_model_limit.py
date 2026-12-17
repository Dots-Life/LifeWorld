"""v3.6 I-13 and I-7 (max-tokens) settlement."""

import json

import pytest

from harbor.environments.lifeworld.actor_failures import actor_execution_failures
from harbor.models.trial.outcome import TrialStatus, deterministic_model_failure, upstream_model_failure


def _row(**changes):
    row = {
        "policy_id": "principal.llm", "actor_id": "lin", "trigger": "dialogue-x",
        "correlation_id": "", "phase": "actor_inference", "world_mutated": False,
    }
    row.update(changes)
    return row


# Board cell v36-r195-board-error-cover/PA-0516/sft_teacher_final/codex, as the
# Engine records it once the participant 409 is mapped to a retirement.
RETIRED = _row(error_code="actor_trial_cancelled", error_type="ActorModelError",
               message="participant owner has been closed", status="CANCELLED", owner="controller")
# The same turn as recorded before the fix (R195): a model-service HTTP error.
LEGACY = _row(error_code="actor_harness_http_error", error_type="ActorModelHTTPError",
              message='participant RPC HTTP 409: {"detail":"participant owner has been closed"}',
              status="MODEL_SERVICE_FAULTED", owner="model_service")
GENUINE = _row(error_code="actor_harness_http_error", error_type="ActorModelHTTPError",
               message="participant RPC HTTP 500: upstream failed",
               status="MODEL_SERVICE_FAULTED", owner="model_service")


def test_actor_turn_in_flight_at_agent_end_does_not_change_the_outcome():
    evidence = {"failure_count": 1, "model_service_failure_count": 0, "failures": [RETIRED]}
    assert actor_execution_failures(evidence) == []


def test_genuine_actor_model_failure_still_fails_the_trial():
    evidence = {"failure_count": 2, "model_service_failure_count": 1, "failures": [RETIRED, GENUINE]}
    failures = actor_execution_failures(evidence)
    assert [f.code for f in failures] == ["actor_model_request_failed"]
    assert failures[0].status == TrialStatus.MODEL_SERVICE_FAULTED


def test_legacy_owner_closed_rows_are_still_reported_until_redeployed():
    # Existing R195 evidence is not rewritten; only new Engines emit RETIRED.
    evidence = {"failure_count": 1, "model_service_failure_count": 1, "failures": [LEGACY]}
    assert [f.code for f in actor_execution_failures(evidence)] == ["actor_model_request_failed"]


# Board cell DeepSeek-V4-Flash-Vision-Exp + dsh lw-p0501-xiamen-birth-precheck.
MAX_TOKENS = 'DSH native turn failed: {"kind": "max-tokens"}'


@pytest.mark.parametrize("reason", [{"kind": "max-tokens"}, MAX_TOKENS])
def test_dsh_max_tokens_is_a_model_side_limit(reason):
    assert upstream_model_failure(reason)


def test_dsh_max_tokens_is_not_retried():
    assert deterministic_model_failure(MAX_TOKENS)


@pytest.mark.parametrize("reason", [{"kind": "cancelled"}, {"kind": "error", "error": {"code": "PROTOCOL"}},
                                    "DSH native turn failed: " + json.dumps({"kind": "interrupted"})])
def test_other_native_turn_ends_stay_protocol_faults(reason):
    assert not upstream_model_failure(reason)
