"""Explicit fixture operation for reducer tests, never an Agent runtime API."""

from lifeworld.core.runtime_coordinator import WorldRuntimeCoordinator


def settle_action(world, reference):
    action = world.async_queue.get(reference)
    if action is not None and action.status == "pending":
        WorldRuntimeCoordinator(world).advance_by(
            max(0, action.barrier_sec() - world.clock.seconds())
        )
    return world.async_queue.get(reference)
