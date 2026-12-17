"""Share the Trial's verification deadline with its read-only model work."""

from contextlib import contextmanager
from contextvars import ContextVar
import time


_deadline: ContextVar[float | None] = ContextVar("verification_deadline", default=None)


@contextmanager
def verification_budget(timeout_sec: float):
    deadline = time.monotonic() + timeout_sec
    parent = _deadline.get()
    token = _deadline.set(min(deadline, parent) if parent is not None else deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def judge_deadline(timeout_sec: float) -> float:
    """Leave time for scorecard validation/persistence before Trial cancellation."""
    now = time.monotonic()
    deadline = now + timeout_sec
    parent = _deadline.get()
    if parent is not None:
        deadline = min(deadline, parent)
    return deadline - min(5.0, max(0.0, deadline - now) * 0.05)
