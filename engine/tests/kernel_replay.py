"""Explicit domain-reducer replay fixture, never a World recovery protocol.

Formal recovery uses complete WorldStateStore cuts. Tests of event reducers may
replay an isolated kernel tail to check projections, schedules and receipts.
"""


def replay_domain_tail(world, snapshot, commits):
    if (
        snapshot["actors"] is not None and snapshot["actors"]["host"]
    ) or (
        world.actor_runtime is not None and world.actor_runtime.registry.registrations()
    ):
        raise ValueError("Actor recovery requires a complete owner cut")
    world.restore(snapshot)
    world.kernel.replay_commits(commits)
    world._settled_to = world.clock.seconds()
    for app in world.ctx._apps.values():
        app.refresh_state()
