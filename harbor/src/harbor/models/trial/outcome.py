from __future__ import annotations

from enum import Enum
import re

from pydantic import BaseModel


class TrialStatus(str, Enum):
    SCORED = "SCORED"
    UNSCORED = "UNSCORED"
    AGENT_FAILED = "AGENT_FAILED"
    # A human operator gave the task back, or their session lease ran out.
    # These are outcomes of the operations layer, not of capability: folding
    # them into AGENT_FAILED would put "the operator went home" into the same
    # bucket as "the attempt was wrong" and quietly depress any human baseline
    # computed from these runs. They publish no reward and are excluded from
    # scored statistics rather than counted as zero.
    ABANDONED = "ABANDONED"
    EXPIRED = "EXPIRED"
    WORLD_ENGINE_FAULTED = "WORLD_ENGINE_FAULTED"
    EVALUATOR_FAULTED = "EVALUATOR_FAULTED"
    MODEL_SERVICE_FAULTED = "MODEL_SERVICE_FAULTED"
    EVIDENCE_FAULTED = "EVIDENCE_FAULTED"


# Statuses that describe an attempt which never reached a scoreable end. They
# are terminal and legitimate; they are simply not evidence about the operator.
UNSCORED_STATUSES = frozenset(
    {TrialStatus.UNSCORED, TrialStatus.ABANDONED, TrialStatus.EXPIRED}
)

# When several failures land on one trial, the most severe one names the trial.
# Infrastructure faults outrank everything: if the World Engine broke, that is
# the story, not whatever the operator or agent did while it was breaking.
# Abandon and expiry sit above SCORED but below a real fault, so a trial the
# operator handed back is not reported as scored, and a trial that both expired
# and hit an evaluator fault is reported as the fault.
STATUS_SEVERITY: dict[TrialStatus, int] = {
    TrialStatus.SCORED: 0,
    TrialStatus.UNSCORED: 0,
    TrialStatus.ABANDONED: 1,
    TrialStatus.EXPIRED: 2,
    TrialStatus.AGENT_FAILED: 3,
    TrialStatus.MODEL_SERVICE_FAULTED: 4,
    TrialStatus.EVIDENCE_FAULTED: 5,
    TrialStatus.EVALUATOR_FAULTED: 6,
    TrialStatus.WORLD_ENGINE_FAULTED: 7,
}

FAULT_STATUSES = frozenset(
    {
        TrialStatus.WORLD_ENGINE_FAULTED,
        TrialStatus.EVALUATOR_FAULTED,
        TrialStatus.MODEL_SERVICE_FAULTED,
        TrialStatus.EVIDENCE_FAULTED,
    }
)

# A trial may finish without publishing a reward only for one of these reasons.
# Anything else silently turning into "no score" is a bug, so the trial layer
# raises instead of persisting an unexplained blank.
REWARD_SUPPRESSING_STATUSES = FAULT_STATUSES | UNSCORED_STATUSES


class TrialFailure(BaseModel):
    status: TrialStatus
    code: str
    owner: str
    phase: str
    message: str
    retryable: bool = False


class ClassifiedTrialError(RuntimeError):
    def __init__(self, failure: TrialFailure):
        super().__init__(failure.message)
        self.failure = failure


class CleanupPendingError(RuntimeError):
    """Owned deletion is accepted but not yet confirmed; task evidence is intact."""

    def __init__(self, message: str, *, resource_uid: str):
        if not isinstance(resource_uid, str) or not resource_uid:
            raise ValueError("pending cleanup requires an exact resource UID")
        super().__init__(message)
        self.resource_uid = resource_uid


class WorldEngineFaultError(ClassifiedTrialError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "world_engine_request_failed",
        phase: str = "world_engine_runtime",
        retryable: bool = True,
    ):
        super().__init__(
            TrialFailure(
                status=TrialStatus.WORLD_ENGINE_FAULTED,
                code=code,
                owner="world_engine",
                phase=phase,
                message=message,
                retryable=retryable,
            )
        )


class EvaluatorFaultError(ClassifiedTrialError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "evaluator_runtime_failed",
        phase: str = "evaluation_runtime",
        retryable: bool = True,
    ):
        super().__init__(
            TrialFailure(
                status=TrialStatus.EVALUATOR_FAULTED,
                code=code,
                owner="evaluator",
                phase=phase,
                message=message,
                retryable=retryable,
            )
        )


class ModelServiceFaultError(ClassifiedTrialError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "model_service_failed",
        retryable: bool = True,
    ):
        super().__init__(
            TrialFailure(
                status=TrialStatus.MODEL_SERVICE_FAULTED,
                code=code,
                owner="model_service",
                phase="model_inference",
                message=message,
                retryable=retryable,
            )
        )


class EvidenceFaultError(ClassifiedTrialError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "evidence_incomplete",
        phase: str = "model_trace",
    ):
        super().__init__(
            TrialFailure(
                status=TrialStatus.EVIDENCE_FAULTED,
                code=code,
                owner="evidence",
                phase=phase,
                message=message,
                retryable=False,
            )
        )


class OperatorAbandonedError(ClassifiedTrialError):
    """A human operator explicitly handed the task back."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "operator_abandoned",
        phase: str = "agent_execution",
    ):
        super().__init__(
            TrialFailure(
                status=TrialStatus.ABANDONED,
                code=code,
                owner="operator",
                phase=phase,
                message=message,
                # The task itself is untouched, so it can be offered again --
                # but to a fresh trial with a fresh world, never by replaying
                # this one on top of a world the operator already moved.
                retryable=False,
            )
        )


class OperatorLeaseExpiredError(ClassifiedTrialError):
    """The operator's session lease ended before they submitted."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "operator_lease_expired",
        phase: str = "agent_execution",
    ):
        super().__init__(
            TrialFailure(
                status=TrialStatus.EXPIRED,
                code=code,
                owner="operator",
                phase=phase,
                message=message,
                retryable=False,
            )
        )


# Model/harness failures that recur on an identical fresh Trial: the request
# shape, context budget or output budget is wrong, not the infrastructure.
# Rerunning the whole Trial only reproduces them (R191: one combination hit the
# same context overflow four times). They are settled once, not retried.
_DETERMINISTIC_MODEL_FAILURES = re.compile(
    r"must not be an empty array"
    r"|context overflow|ContextOverflowError|ContextWindowExceeded"
    r"|exceeds the model'?s maximum context length|prompt is too long"
    r'|"kind":\s*"max-tokens"',
    re.IGNORECASE,
)


def deterministic_model_failure(message: str) -> bool:
    return bool(_DETERMINISTIC_MODEL_FAILURES.search(message or ""))


# A native harness reporting an upstream model request failure (DSH wraps the
# provider response in its turn/end reason). These are model-service faults,
# not World Engine protocol faults (v3.6 I-7).
_UPSTREAM_MODEL_ERROR_CODES = frozenset(
    {"SERVER", "RATE_LIMIT", "OVERLOADED", "TIMEOUT", "CONNECTION", "NETWORK"}
)
_UPSTREAM_HTTP_STATUS = re.compile(r'(?:^|["\s:])(5\d\d)\b|\b(429)\b')
_UPSTREAM_MARKERS = re.compile(
    r"litellm\.|Received Model Group="
    r"|stream idle timeout|headers timed out"
    r"|stream closed before response\.completed|socket hang up|ECONNRESET",
    re.IGNORECASE,
)
# A turn ended by the model's own output limit is a model-side limit, not a
# native protocol fault; it is deterministic (see _DETERMINISTIC_MODEL_FAILURES).
_MODEL_LIMIT_TURN_ENDS = frozenset({"max-tokens"})
_MODEL_LIMIT_MESSAGE = re.compile(r'"kind":\s*"max-tokens"')


def upstream_model_failure(reason) -> bool:
    """True when a native turn error carries an upstream model failure.

    ``reason`` is the harness's structured turn-end reason (a dict) or the
    message string that embeds it.
    """
    if isinstance(reason, dict):
        if reason.get("kind") in _MODEL_LIMIT_TURN_ENDS:
            return True
        error = reason.get("error") if isinstance(reason.get("error"), dict) else {}
        if reason.get("kind") == "error" and error.get("code") in _UPSTREAM_MODEL_ERROR_CODES:
            return True
        message = error.get("message") if isinstance(error.get("message"), str) else ""
    elif isinstance(reason, str):
        message = reason
    else:
        return False
    if _MODEL_LIMIT_MESSAGE.search(message):
        return True
    head = message.lstrip()[:8]
    return bool(
        re.match(r"(5\d\d|429)\b", head)
        or _UPSTREAM_MARKERS.search(message)
        or ('"code": "SERVER"' in message or '"code":"SERVER"' in message)
        or ("native turn failed" in message and _UPSTREAM_HTTP_STATUS.search(message))
    )


# World fast-forward states written to ``agent/world-idle.jsonl``. The last one
# says whether the controller was advancing an idle world when a limit fired.
_IDLE_ACTIVE_STATES = frozenset(
    {"FAST_FORWARD_STARTED", "FAST_FORWARD_HEARTBEAT", "FAST_FORWARD_CHUNK_COMPLETED",
     "FAST_FORWARD_SCHEDULE_OVERDUE"}
)
# The limit's own cancellation of an in-progress fast-forward is written up to
# this many seconds after the termination request.
IDLE_CANCELLATION_SLACK_SEC = 120.0


def idle_wait_from_world_idle(lines, *, requested_at: float, cancelled_at: float | None):
    """Decide whether the agent was idle, waiting on the world, at a limit.

    ``lines`` are the decoded ``world-idle.jsonl`` records in order;
    ``cancelled_at`` is the file's last write time (POSIX seconds). Idle means
    the latest record shows fast-forward in progress, or that fast-forward was
    cancelled by the limit itself (cancellation recorded no earlier than the
    request and within the slack). A cancellation earlier than the request
    means native activity resumed: the agent was working, not waiting.
    """
    last = None
    for line in lines:
        if isinstance(line, dict) and isinstance(line.get("state"), str):
            last = line["state"]
    if last in _IDLE_ACTIVE_STATES:
        return True
    if last == "FAST_FORWARD_CANCELLED" and cancelled_at is not None:
        return requested_at - 1.0 <= cancelled_at <= requested_at + IDLE_CANCELLATION_SLACK_SEC
    return False
