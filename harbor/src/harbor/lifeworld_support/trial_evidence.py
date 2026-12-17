"""Trial evidence ownership and the deferred model-evidence journal."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

#: Journal written when a Trial's verdict is final but its model evidence is not.
JOURNAL = "model-evidence-retry.json"
SCORING_FAILURE_CODES = frozenset(
    {
        "judge_deadline",
        "judge_api_error",
        "judge_output_limit",
        "judge_evidence_read_limit",
        "verifier_timeout",
    }
)


class JudgeContinuationConfigurationError(RuntimeError):
    """Judge scoring continuation lacks its model gateway configuration."""


@contextmanager
def trial_evidence_owner(directory: Path, *, exclusive=False, create=True):
    """Hold a shared (or exclusive) lock on a Trial directory's evidence."""
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        directory / ".archive.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    with os.fdopen(descriptor, "a") as owner:
        if not stat.S_ISREG(os.fstat(owner.fileno()).st_mode):
            raise ValueError("Trial evidence lock must be a regular file")
        fcntl.flock(
            owner, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
        )
        yield


def read_identity_document(path, limit):
    """Read a bounded JSON object, never through a symlink or a device."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid Trial identity document")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Trial identity document exceeds its read budget")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Trial identity document must be an object")
    return value


def _json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + uuid4().hex + ".tmp")
    with temporary.open("x") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def defer_export(result, directory: Path, gateway: str, code: str, cause: str) -> None:
    """Commit the exact verdict before the temporary evidence fault suppresses it."""
    from harbor.environments.lifeworld.judge_recovery import pending_scoring

    scoring = pending_scoring(directory, result.trial_name)
    _json(
        directory / JOURNAL,
        {
            "trial": result.trial_name,
            "source": str(directory),
            "gateway": gateway,
            "status": "pending",
            "attempts": 0,
            "retry_after": time.time(),
            "failure_code": code,
            "cause": cause[:8192],
            "queued_at": datetime.now(UTC).isoformat(),
            "original_status": result.status,
            "original_exception": result.exception_info.model_dump(mode="json")
            if result.exception_info
            else None,
            "original_verifier": result.verifier_result.model_dump(mode="json")
            if result.verifier_result
            else None,
            "judge_pending": scoring,
            "judge_continuation": scoring,
            "scoring_interruption": bool(
                scoring
                and result.agent_execution is not None
                and result.agent_execution.finished_at is not None
                and result.exception_info is not None
                and result.exception_info.exception_type == "CancelledError"
            ),
            "scoring_failures": [
                failure.model_dump(mode="json")
                for failure in result.failures
                if scoring and failure.code in SCORING_FAILURE_CODES
            ],
        },
    )
    result.model_evidence_pending = True
