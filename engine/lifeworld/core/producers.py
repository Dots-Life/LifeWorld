"""Neutral producer identity resolution shared by event contracts and projections."""

from __future__ import annotations

import re


_SOURCE_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]*$")
_SOURCE_SEGMENT = re.compile(r"^[\w][\w.·-]*$")
_NAMESPACE_PRODUCERS = {
    "actor": "actor",
    "offline": "offline_data",
    "system": None,
    "task": "task_world",
}
_PASSTHROUGH_NAMESPACES = frozenset({"app"})


def producer_system_for_source(source: str) -> str:
    """Resolve an exact current Event.source to its producer identifier."""
    if not isinstance(source, str):
        raise TypeError("Event.source must be a string")
    if not source or source != source.strip():
        raise ValueError("Event.source must be an exact non-empty string")
    if ":" not in source:
        if not _SOURCE_IDENTIFIER.fullmatch(source):
            raise ValueError(
                "bare Event.source must be an exact producer identifier"
            )
        return source

    namespace, separator, value = source.partition(":")
    if (
        not separator
        or namespace not in _NAMESPACE_PRODUCERS
        and namespace not in _PASSTHROUGH_NAMESPACES
        or not _SOURCE_SEGMENT.fullmatch(value)
    ):
        raise ValueError(
            f"Event.source uses an unknown or malformed namespace: {source!r}"
        )
    if namespace in _PASSTHROUGH_NAMESPACES:
        return source
    producer = _NAMESPACE_PRODUCERS[namespace]
    return value if producer is None else producer
