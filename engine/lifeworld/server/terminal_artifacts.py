"""Controller-only terminal projections, read within one World lifecycle."""

from lifeworld.verifier.record_projection import project_record_truths

TERMINAL_ARTIFACT_PATHS = frozenset(
    {
        "/state",
        "/calllog",
        "/worldtime",
        "/evidence",
        "/persisted-state",
    }
)


def terminal_artifact(state, path):
    if path == "/persisted-state":
        return state.persisted_snapshot()
    if path == "/worldtime":
        return {"world_time": state.world.clock.iso()}
    if path == "/calllog":
        return {"calls": state.call_log}
    if path == "/state":
        world = state.world
        result = state.svc.describe()
        result["current_user"] = state.persona_id
        result["world_time"] = world.clock.iso()
        result["world_start"] = world.clock.iso_at(0)
        result["pending_actions"] = [
            {
                "ref": action.ref,
                "app_id": action.app_id,
                "description": action.description,
                "resolve_at": world.clock.iso_at(action.resolve_at_sec),
                "blocked_on": (
                    action.interrupt.prompt
                    if action.active_interrupt(world.clock.seconds())
                    else None
                ),
            }
            for action in world.async_queue.all_pending()
        ]
        return result
    if path == "/evidence":
        if state.task_package is None:
            raise ValueError("personal workspaces have no verifier evidence contract")
        from lifeworld.kernel.component_faults import component_health
        world = state.world
        # Scoring uses the Task's declared projections, never the owner snapshot.
        return {
            "schema_id": "lifeworld.evidence",
            "task_id": state.task_package.task_id,
            "world_time": world.clock.iso(),
            "world_sec": world.clock.seconds(),
            "world_start": world.clock.iso_at(0),
            "world_handoff": world.clock.iso_at(world.handoff_sec),
            "elapsed_sec": max(0, world.clock.seconds() - world.handoff_sec),
            "typed_truths": state.typed_truth_projection(),
            "record_truths": project_record_truths(
                world,
                state.task_package.verification_queries,
                state.persona_id,
                state.task_package.task_id,
            ),
            "actors": world.actor_runtime.evidence(),
            "components": component_health(world),
            "calls": state.call_log,
        }
    raise ValueError("unknown terminal artifact: " + path)
