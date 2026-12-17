"""LifeWorld core — event bus, clock, RNG, base classes, world orchestrator."""

from .base_app import BaseApp, tool
from .base_system import BaseSystem
from .clock import WorldClock
from .event_bus import EventBus
from .event_contracts import (
    AudienceContract,
    EventContract,
    EventContractError,
    EventContractRegistry,
    PayloadSchema,
)
from .events import (
    CATEGORY_NOISE,
    CATEGORY_SYSTEM,
    CATEGORY_USER,
    CATEGORY_WORLD,
    ENGINE_VERSION,
    Event,
    EventAudience,
    SystemEvents,
    UserEvents,
    WorldEvents,
)
from .rng import DeterministicRNG
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .world import World, WorldContext


def __getattr__(name: str):
    if name in {"World", "WorldContext"}:
        from .world import World, WorldContext

        return {"World": World, "WorldContext": WorldContext}[name]
    raise AttributeError(name)

__all__ = [
    "BaseApp",
    "tool",
    "BaseSystem",
    "WorldClock",
    "EventBus",
    "Event",
    "EventAudience",
    "ENGINE_VERSION",
    "AudienceContract",
    "EventContract",
    "EventContractError",
    "EventContractRegistry",
    "PayloadSchema",
    "WorldEvents",
    "SystemEvents",
    "UserEvents",
    "CATEGORY_WORLD",
    "CATEGORY_SYSTEM",
    "CATEGORY_USER",
    "CATEGORY_NOISE",
    "DeterministicRNG",
    "World",
    "WorldContext",
]
