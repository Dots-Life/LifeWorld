"""Actor execution faults have the same owners in live health and final scoring."""

import json
from collections.abc import Mapping
from typing import cast

from harbor.models.trial.outcome import TrialFailure, TrialStatus


_TRANSIENT_ACTOR_CODES = {
    "actor_harness_timeout",
    "actor_harness_transport_error",
    "actor_tool_delivery_timeout",
}


def actor_execution_failures(evidence: Mapping[str, object]) -> list[TrialFailure]:
    total = evidence.get("failure_count")
    model = evidence.get("model_service_failure_count")
    if type(total) is not int or type(model) is not int or not 0 <= model <= total:
        return [
            TrialFailure(
                status=TrialStatus.EVIDENCE_FAULTED,
                code="actor_failure_evidence_invalid",
                owner="evidence",
                phase="actor_inference",
                message="Actor failure counts are absent or inconsistent",
            )
        ]
    retained_rows = evidence.get("failures", [])
    if not isinstance(retained_rows, list):
        raise ValueError("Actor retained failures must be an array")
    retained_objects = [
        cast(dict[str, object], row)
        for row in cast(list[object], retained_rows)
        if isinstance(row, dict)
    ]
    model_rows = [
        row
        for row in retained_objects
        if row.get("status") == "MODEL_SERVICE_FAULTED"
        and row.get("owner") == "model_service"
    ]
    failures = []
    if model:
        failures.append(
            TrialFailure(
                status=TrialStatus.MODEL_SERVICE_FAULTED,
                code="actor_model_request_failed",
                owner="model_service",
                phase="actor_inference",
                message=f"{model} Actor model requests failed",
                # Retry a new Trial, never replay an uncertain Actor turn or
                # its committed tools. Missing/truncated or permanent evidence
                # cannot be reclassified as a transient transport failure.
                retryable=len(model_rows) == model
                and all(
                    row.get("error_code") in _TRANSIENT_ACTOR_CODES
                    for row in model_rows
                ),
            )
        )
    human_expiry = [
        row
        for row in cast(list[object], retained_rows)
        if isinstance(row, dict)
        and cast(dict[str, object], row).get("owner") == "human_user"
        and cast(dict[str, object], row).get("status") == "EXPIRED"
    ]
    if human_expiry:
        failures.append(
            TrialFailure(
                status=TrialStatus.EXPIRED,
                code="human_input_timeout",
                owner="operator",
                phase="user_interaction",
                message="人工用户未在会话时限内提交输入",
            )
        )
    controller_retired = [
        row
        for row in retained_objects
        if row.get("owner") == "controller"
        and row.get("status") == "CANCELLED"
        and row.get("error_code") == "actor_trial_cancelled"
    ]
    remaining = total - model - len(human_expiry) - len(controller_retired)
    if remaining > 0:
        retained = evidence.get("failures", [])
        if not isinstance(retained, list):
            raise ValueError("Actor retained failures must be an array")
        details = json.dumps(retained, ensure_ascii=False)
        integrity = any(
            isinstance(row, dict)
            and cast(dict[str, object], row).get("owner") == "actor_integrity"
            for row in cast(list[object], retained)
        )
        failures.append(
            TrialFailure(
                status=TrialStatus.WORLD_ENGINE_FAULTED,
                code="actor_publication_integrity"
                if integrity
                else "actor_policy_failed",
                owner="world_engine",
                phase="actor_publication" if integrity else "actor_inference",
                message=f"{remaining} Actor executions failed; retained failures: {details}",
            )
        )
    return failures
