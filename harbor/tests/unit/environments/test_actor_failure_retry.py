"""Only complete evidence of transient Actor faults permits a fresh Trial."""

import pytest

from harbor.environments.lifeworld.actor_failures import actor_execution_failures
from harbor.models.trial.outcome import TrialFailure, TrialStatus




def test_truncated_actor_failure_ledger_cannot_certify_transience():
    failures = actor_execution_failures(
        {
            "failure_count": 2,
            "model_service_failure_count": 2,
            "failures": [
                {
                    "owner": "model_service",
                    "status": "MODEL_SERVICE_FAULTED",
                    "error_code": "actor_harness_timeout",
                }
            ],
        }
    )
    assert not failures[0].retryable


def test_controller_retirement_does_not_add_actor_infrastructure_failure():
    cancelled = {
        "owner": "controller",
        "status": "CANCELLED",
        "error_code": "actor_trial_cancelled",
    }
    evidence = {
        "failure_count": 1,
        "model_service_failure_count": 0,
        "failures": [cancelled],
    }
    assert actor_execution_failures(evidence) == []
    # A different source or an absent ledger row cannot be silently ignored.
    assert actor_execution_failures(
        {**evidence, "failures": [{**cancelled, "owner": "actor_policy"}]}
    )
    assert actor_execution_failures({**evidence, "failure_count": 2})
