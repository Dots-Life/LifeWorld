"""How a human-operated session ended, and who owns that ending.

A manual trial used to have exactly one way to stop: the operator pressed the
finish button. Everything else -- walking away, losing the connection, hitting a
broken desktop -- arrived as a cancellation or a timeout and was recorded as an
agent failure. That conflation is the problem this module exists to remove.

The distinction matters because these outcomes have different owners. A
submitted session is evidence about the task and about the operator's work. An
abandoned or expired one is evidence about the operations layer and must not
enter a human baseline as a zero. An infrastructure fault is evidence about us.
Collapsing them makes a human baseline read lower than reality by exactly the
rate at which our own scheduling and infrastructure fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from harbor.models.trial.outcome import (
    EvaluatorFaultError,
    OperatorAbandonedError,
    OperatorLeaseExpiredError,
)

_MAX_REASON_CHARS = 2000


class ManualOutcomeKind(StrEnum):
    """The four ways a human-operated session can reach an end."""

    # The operator says the task is done. This is the only outcome that earns a
    # verifier run, because it is the only one claiming a result exists.
    SUBMITTED = "submitted"
    # The operator handed the task back without claiming a result.
    ABANDONED = "abandoned"
    # The operator's lease ended before they submitted.
    EXPIRED = "expired"
    # The operator reports the environment, not the task, defeated them.
    INFRA_FAULT = "infra_fault"


#: Outcomes that must never be scored. Kept as data rather than as branches so a
#: new outcome cannot be added without deciding which side of this line it sits
#: on.
UNSCORED_OUTCOMES = frozenset(
    {
        ManualOutcomeKind.ABANDONED,
        ManualOutcomeKind.EXPIRED,
        ManualOutcomeKind.INFRA_FAULT,
    }
)


def _clean_reason(value: str | None, *, field: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise TypeError(f"{field} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{field} must not be blank when provided")
    if len(text) > _MAX_REASON_CHARS:
        raise ValueError(f"{field} exceeds {_MAX_REASON_CHARS} characters")
    return text


@dataclass(frozen=True)
class ManualOutcome:
    """One terminal fact about a human-operated session."""

    kind: ManualOutcomeKind
    at: datetime
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.at.tzinfo is None or self.at.utcoffset() is None:
            raise ValueError("manual outcome timestamp must be timezone-aware")
        # Abandon and infra-fault are operator claims about *why*; an
        # unexplained one is useless for the task-quality loop that consumes
        # them, so the reason is mandatory rather than nice to have.
        if (
            self.kind
            in {
                ManualOutcomeKind.ABANDONED,
                ManualOutcomeKind.INFRA_FAULT,
            }
            and not self.reason
        ):
            raise ValueError(f"{self.kind.value} requires an explicit reason")

    @classmethod
    def submitted(cls, *, at: datetime | None = None) -> "ManualOutcome":
        return cls(kind=ManualOutcomeKind.SUBMITTED, at=at or datetime.now(UTC))

    @classmethod
    def abandoned(cls, reason: str, *, at: datetime | None = None) -> "ManualOutcome":
        return cls(
            kind=ManualOutcomeKind.ABANDONED,
            at=at or datetime.now(UTC),
            reason=_clean_reason(reason, field="abandon reason"),
        )

    @classmethod
    def expired(
        cls, reason: str | None = None, *, at: datetime | None = None
    ) -> "ManualOutcome":
        return cls(
            kind=ManualOutcomeKind.EXPIRED,
            at=at or datetime.now(UTC),
            reason=_clean_reason(reason, field="expiry reason"),
        )

    @classmethod
    def infra_fault(cls, detail: str, *, at: datetime | None = None) -> "ManualOutcome":
        return cls(
            kind=ManualOutcomeKind.INFRA_FAULT,
            at=at or datetime.now(UTC),
            reason=_clean_reason(detail, field="infrastructure fault detail"),
        )

    @property
    def scoreable(self) -> bool:
        """Whether this ending claims a result the verifier should judge."""
        return self.kind not in UNSCORED_OUTCOMES

    def as_dict(self) -> dict[str, str | None]:
        return {
            "kind": self.kind.value,
            "at": self.at.isoformat().replace("+00:00", "Z"),
            "reason": self.reason,
        }

    def to_trial_error(self) -> Exception | None:
        """The classified error this outcome must raise, if any.

        Returning an error rather than setting a status keeps one rule in one
        place: the trial layer already routes ``ClassifiedTrialError`` into
        failures, reward suppression, and the lifecycle record, so a non-scored
        manual ending travels the same audited path as any other fault.
        """
        match self.kind:
            case ManualOutcomeKind.SUBMITTED:
                return None
            case ManualOutcomeKind.ABANDONED:
                return OperatorAbandonedError(
                    f"the operator abandoned this trial: {self.reason}"
                )
            case ManualOutcomeKind.EXPIRED:
                return OperatorLeaseExpiredError(
                    self.reason
                    or "the operator session lease expired before submission"
                )
            case ManualOutcomeKind.INFRA_FAULT:
                # Reported by the operator, owned by us. It is an evaluator
                # fault so it suppresses the reward and shows up in the fault
                # accounting instead of the operator's record.
                return EvaluatorFaultError(
                    f"the operator reported an infrastructure fault: {self.reason}",
                    code="operator_reported_infra_fault",
                    phase="agent_execution",
                )
        raise AssertionError(f"unhandled manual outcome: {self.kind}")
