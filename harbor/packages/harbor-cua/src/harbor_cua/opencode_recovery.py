"""Bound the pinned native server's overflow recovery without trimming history."""

from dataclasses import dataclass, field
import re
import time

from harbor.agents.installed.base import AgentAPIError
from harbor.models.trial.outcome import ModelServiceFaultError

_TRANSIENT_OPENCODE_ERROR = re.compile(
    r"headers timed out|timed out|timeout|stream idle timeout"
    r"|stream closed before response\.completed|socket hang up|econnreset"
    r"|fetch failed|connection reset|service unavailable|bad gateway"
    r"|gateway timeout|overloaded|rate[_\s-]?limit"
    r"|\b(?:status|HTTP)\s*(?:429|500|502|503|504)\b",
    re.IGNORECASE,
)


def is_transient_opencode_error(error) -> bool:
    if error is None:
        return False
    if isinstance(error, dict):
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        if data.get("statusCode") in {429, 500, 502, 503, 504} or data.get("isRetryable") is True:
            return True
    return bool(_TRANSIENT_OPENCODE_ERROR.search(str(error)))


@dataclass
class OverflowRecovery:
    timeout: float = 180.0
    max_attempts: int = 3
    attempts: int = 0
    phase: str | None = None
    deadline: float | None = None
    active_message: dict = field(default_factory=dict)
    seen_progress: set = field(default_factory=set)

    def progress(self, identity):
        # Repeated busy/status frames are not progress. Time is host monotonic,
        # independent of the desktop's clock and ordinary sleep acceleration.
        if self.phase is not None and identity not in self.seen_progress:
            self.seen_progress.add(identity)
            self.deadline = time.monotonic() + self.timeout

    def overflow(self, error):
        if (
            not isinstance(error, dict)
            or error.get("name") != "ContextOverflowError"
            or self.active_message.get("summary")
            or self.phase in {"awaiting_compaction", "compacting"}
        ):
            if is_transient_opencode_error(error):
                raise ModelServiceFaultError(
                    "OpenCode transient session error: " + str(error),
                    code="opencode_model_transient_failed",
                    retryable=True,
                )
            raise AgentAPIError("OpenCode session failed: " + str(error))
        self.attempts += 1
        if self.attempts > self.max_attempts:
            raise AgentAPIError(
                "OpenCode overflow recovery exhausted without business progress"
            )
        self.phase = "awaiting_compaction"
        self.seen_progress.clear()
        self.deadline = time.monotonic() + self.timeout

    def message(self, info):
        self.active_message = info
        # In 1.18.31 recoverable overflow is session.error only. An error on
        # the assistant record is terminal (including disabled auto/summary).
        if info.get("error"):
            err = info["error"]
            if is_transient_opencode_error(err):
                raise ModelServiceFaultError(
                    "OpenCode transient model request failed: " + str(err),
                    code="opencode_model_transient_failed",
                    retryable=True,
                )
            raise AgentAPIError("OpenCode model request failed: " + str(err))
        if info.get("summary") or info.get("agent") == "compaction":
            if self.phase is not None:
                self.phase = "compacting"
                self.progress(("summary", info["id"], info.get("finish")))
            return False
        if self.phase == "resuming":
            self.progress(("resume", info["id"], info.get("finish")))
            if info.get("finish") in {"tool-calls", "stop"}:
                self.phase = None
                self.deadline = None
                self.attempts = 0
                self.seen_progress.clear()
        return self.phase is None and info.get("finish") == "stop"

    def compacted(self):
        if self.phase is not None:
            self.phase = "resuming"
            self.progress(("compacted", self.attempts))

    def remaining(self):
        if self.deadline is None:
            return None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise AgentAPIError(
                "OpenCode overflow recovery made no progress before its deadline"
            )
        return remaining
