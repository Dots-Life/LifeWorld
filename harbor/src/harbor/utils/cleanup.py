"""Carry the enclosing cleanup deadline into provider tasks and worker threads."""

from contextlib import contextmanager
from contextvars import ContextVar
import time


_deadline: ContextVar[float | None] = ContextVar(
    "resource_cleanup_deadline", default=None
)


@contextmanager
def cleanup_budget(timeout_sec: float):
    deadline = time.monotonic() + timeout_sec
    parent = _deadline.get()
    token = _deadline.set(min(parent, deadline) if parent is not None else deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def cleanup_deadline(timeout_sec: float) -> float:
    """A local wait must leave the parent time to join and persist its receipt."""
    deadline = time.monotonic() + timeout_sec
    parent = _deadline.get()
    return min(deadline, parent - 0.1) if parent is not None else deadline
