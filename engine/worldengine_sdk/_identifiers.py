"""Scoped deterministic identifiers for construction; ordinary runtime uses UUIDs."""

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
from uuid import uuid4

_active = ContextVar("lifeworld_identifier_scope", default=None)


def new_identifier():
    scope = _active.get()
    if scope is None:
        return uuid4().hex
    scope[1] += 1
    return hashlib.sha256(f"{scope[0]}:{scope[1]}".encode()).hexdigest()[:32]


@contextmanager
def identifier_scope(namespace):
    token = _active.set([namespace, 0])
    try:
        yield
    finally:
        _active.reset(token)
