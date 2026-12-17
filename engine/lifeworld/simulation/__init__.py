"""Declarative, replayable social-process simulation."""

from .host import BackgroundProcessHost
from .processes import (
    ProcessContext,
    ProcessDecision,
    ProcessDefinitionError,
    ProcessSpec,
    known_process_kinds,
)

__all__ = [
    "BackgroundProcessHost", "ProcessContext", "ProcessDecision",
    "ProcessDefinitionError", "ProcessSpec", "known_process_kinds",
]
