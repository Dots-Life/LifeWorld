"""BaseSystem — state ownership and lifecycle for a domain mechanism.

A System is the sole writer of its state. Runtime changes are applied inside a
Kernel transaction: commands validate and plan changes; subscribed reducers
consume admitted events and update only their own state. Cross-domain atomic
work is coordinated by Kernel plans/transactions, not writes to another System's
containers or ad-hoc runtime mutation methods.

Systems may read other owners through explicit read-only query interfaces.
Trusted backend truth reads and resident observations have different contracts;
App/Actor observation entrypoints must preserve projection and access policy.
Builders may initialize each owner through its build-time methods. This is a
separate lifecycle from runtime commands, and must be explicit in the builder.

Contract:
- ``name``: unique state owner identifier.
- ``register()``: register commands, queries and event handlers at world init.
- ``snapshot()`` / ``restore(state)``: persist and restore owned state.

Macro/meso/micro describe representation scale, not a mandatory call stack.
See doc/v1.6/09_city-mechanism-architecture.md for the current design baseline.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .world import WorldContext


class BaseSystem(ABC):
    name: str = "base"
    business_records: tuple[Any, ...] = ()
    business_correlations: tuple[Any, ...] = ()

    def __init__(self, ctx: "WorldContext"):
        self.ctx = ctx

    @abstractmethod
    def register(self) -> None:
        """Subscribe this system's handlers to the event bus."""

    @abstractmethod
    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable dump of all owned state."""

    @abstractmethod
    def restore(self, state: dict[str, Any]) -> None:
        """Restore owned state from a snapshot dict."""

    def transaction_participants(self, event):
        """State owners reduced by this handler, enrolled before dispatch."""
        return (self,)

    @property
    def model_parameters(self):
        return self.ctx.get_system("world_data").model(self.name)

    # Convenience helpers for subclasses.

    def _publish(self, event):
        event = replace(event, source=f"system:{self.name}")
        kernel = getattr(self.ctx, "kernel", None)
        if kernel is None:
            return self.ctx.bus.publish(event)
        return kernel.event_port.publish(event)

    def _rng(self):
        return self.ctx.rng.stream(self.name)
