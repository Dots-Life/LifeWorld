"""Execute a private Task history through ordinary, authorized business ports."""

from __future__ import annotations
from copy import deepcopy
import hashlib

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.clock import parse_world_datetime
from lifeworld.composition.values import digest
from .plan import validate_program


def pointer(value, path):
    current = value
    if path == "":
        return deepcopy(current)
    if not isinstance(path, str) or not path.startswith("/"):
        raise AppPackageError("history output path must be a JSON pointer")
    for part in path[1:].split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        try:
            current = current[int(key)] if isinstance(current, list) else current[key]
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            raise AppPackageError("missing history result field: " + path) from exc
    return deepcopy(current)


def inputs(value, results):
    if isinstance(value, dict):
        if "$result" in value:
            row = value["$result"]
            if row["step"] not in results:
                raise AppPackageError("unresolved history result: " + row["step"])
            return pointer(results[row["step"]], row["pointer"])
        return {k: inputs(v, results) for k, v in value.items()}
    if isinstance(value, list):
        return [inputs(v, results) for v in value]
    return deepcopy(value)


def _advance(world, target, remaining, *, stage, limit, progress=None):
    # Use normal settlement so fulfillment, expiration and business timers keep
    # their causal order. No Actor LLM is configured during private prehistory.
    if target < world.clock.seconds():
        raise AppPackageError("history cannot move time backwards")
    while world._settled_to < target:
        if remaining[0] <= 0:
            raise AppPackageError(
                f"history settlement budget exhausted: stage={stage}; "
                f"used_moments={limit - remaining[0]}; max_moments={limit}; "
                f"settled_to={world._settled_to}; target_world_sec={target}. "
                "Budget counts background settlement moments as well as history calls; "
                "shorten the opening interval or explicitly raise opening.max_moments."
            )
        before = world._settled_to
        world.settle_until(target, max_moments=1)
        remaining[0] -= 1
        if progress:
            progress()
        if world.actor_runtime and world.actor_runtime.has_pending_inference():
            raise AppPackageError(
                "history requires an explicit scripted business response, not model inference"
            )
        if world._settled_to == before:
            raise AppPackageError("history settlement made no progress")
    if remaining[0] <= 0:
        raise AppPackageError(
            f"history settlement budget exhausted: stage={stage}; "
            f"used_moments={limit - remaining[0]}; max_moments={limit}; "
            f"settled_to={world._settled_to}; target_world_sec={target}. "
            "Budget counts background settlement moments as well as history calls; "
            "shorten the opening interval or explicitly raise opening.max_moments."
        )
    world.settle_until(target, max_moments=1)
    remaining[0] -= 1
    if progress:
        progress()
    if world.actor_runtime and world.actor_runtime.has_pending_inference():
        raise AppPackageError(
            "history requires scripted responses rather than model inference"
        )
    world.clock.rebase(target)


def execute_opening(world, program, *, actors=None, progress=None):
    if program is None:
        world.opening_receipt = None
        return
    plan = validate_program(program)
    current_step = "接口检查"
    completed_steps = 0
    remaining = [plan["max_moments"]]

    def report():
        if progress:
            progress(
                current_step=current_step,
                completed_steps=completed_steps,
                total_steps=len(plan["steps"]),
                used_moments=plan["max_moments"] - remaining[0],
                settled_at=world.clock.iso_at(world._settled_to),
                handoff_at=plan["handoff_at"],
            )

    report()
    if world.opening_receipt is not None:
        if world.opening_receipt["program_digest"] != plan["content_digest"]:
            raise AppPackageError("opening state belongs to a different Task program")
        return
    if world.clock.mode != "frozen":
        raise AppPackageError("Task history must run before the live clock starts")
    from lifeworld.server.service import WorldMCPService

    service = WorldMCPService(world)
    host = world.get_system("plugins") if world.ctx.has_system("plugins") else None
    from .actors import prepare_actor_steps, execute_actor_step

    actor_steps = prepare_actor_steps(world, plan["steps"], actors)
    # Resolve every operation and organizational principal before the first write.
    for step in plan["steps"]:
        if step["kind"] == "app":
            if step["actor"]:
                from lifeworld.world_data.materializer import has_declared_reference

                if not has_declared_reference(world, "identity", step["actor"]):
                    raise AppPackageError(
                        step["id"] + ": history customer has no declared identity"
                    )
            if (
                step["target"] not in world.apps
                or f"{step['target']}.{step['operation']}" not in service.tool_names()
            ):
                raise AppPackageError(
                    step["id"] + ": history targets an unavailable App operation"
                )
        elif step["kind"] == "organization":
            runtime = host.instances.get(step["target"]) if host else None
            if runtime is None or step["operation"] not in runtime.plugin.commands:
                raise AppPackageError(
                    step["id"] + ": history targets an unavailable organization command"
                )
            owner = runtime.binding.get("operator_ref") or runtime.binding.get(
                "organization_ref"
            )
            if (
                not owner
                or step.get("actor") != owner
                or world.get_system("organizations").get(owner) is None
            ):
                raise AppPackageError(
                    step["id"]
                    + ": history may only use the target organization's bound principal"
                )
            runtime._check_identity(owner, "")
    results, receipts = {}, []
    store = getattr(world.ctx, "documents", None)
    previous_factory = getattr(store, "id_factory", None) if store is not None else None
    counter = [0]

    def document_id():
        counter[0] += 1
        return hashlib.sha256(
            f"{plan['content_digest']}:{counter[0]}".encode()
        ).hexdigest()[:32]

    if store is not None:
        store.id_factory = document_id
    try:
        for step in plan["steps"]:
            current_step = step["id"]
            report()
            target = world.clock.sec_of(parse_world_datetime(step["at"]))
            _advance(
                world,
                target,
                remaining,
                stage=step["id"] + " @ " + step["at"],
                limit=plan["max_moments"],
                progress=report,
            )
            if step["kind"] == "check":
                actual, expected = (
                    inputs(step["actual"], results),
                    inputs(step["expected"], results),
                )
                if actual != expected:
                    raise AppPackageError(step["id"] + ": history assertion failed")
                result = {"matched": True}
            else:
                arguments = inputs(step["inputs"], results)
                request_id = "opening:" + plan["content_digest"] + ":" + step["id"]
                if step["kind"] == "app":
                    app = world.apps[step["target"]]
                    original = (
                        world.ctx.current_user,
                        world.ctx.current_user_name,
                        app.current_user,
                    )
                    try:
                        if step["actor"]:
                            world.ctx.current_user = step["actor"]
                            world.ctx.current_user_name = world.get_system(
                                "identity"
                            ).subjects[step["actor"]]["name"]
                            app.set_user(step["actor"])
                        result = service.call_tool(
                            f"{step['target']}.{step['operation']}",
                            arguments,
                            request_id=request_id,
                            source="app-service",
                        )
                    finally:
                        (
                            world.ctx.current_user,
                            world.ctx.current_user_name,
                            previous_user,
                        ) = original
                        app.set_user(previous_user)
                        app.refresh_state()
                elif step["kind"] == "actor":
                    result = execute_actor_step(
                        world, actor_steps[step["id"]], step, arguments, request_id
                    )
                else:
                    runtime = host.instances[step["target"]]
                    result = runtime.command(
                        step["operation"],
                        arguments,
                        actor_id=step["actor"],
                        request_id=request_id,
                        idempotency_key=request_id,
                    )
                for assertion in step["expected"]:
                    if pointer(result, assertion["pointer"]) != inputs(
                        assertion["equals"], results
                    ):
                        raise AppPackageError(
                            step["id"]
                            + ": business result did not meet the declared opening condition"
                        )
                if (
                    isinstance(result, dict)
                    and result.get("error")
                    and not step["expected"]
                ):
                    raise AppPackageError(
                        step["id"]
                        + ": business operation rejected the opening request: "
                        + str(
                            {
                                key: result.get(key)
                                for key in ("error", "error_code", "status")
                                if result.get(key)
                            }
                        )[:1200]
                    )
            results[step["id"]] = deepcopy(result)
            receipts.append(
                dict(step=step["id"], at=step["at"], result=deepcopy(result))
            )
            completed_steps += 1
            report()
        handoff = world.clock.sec_of(parse_world_datetime(plan["handoff_at"]))
        current_step = "推进至交接时刻"
        report()
        _advance(
            world,
            handoff,
            remaining,
            stage="handoff @ " + plan["handoff_at"],
            limit=plan["max_moments"],
            progress=report,
        )
        world.handoff_sec = handoff
        world.opening_receipt = dict(
            program_digest=plan["content_digest"],
            starts_at=plan["starts_at"],
            handoff_at=plan["handoff_at"],
            calls=receipts,
            result_digest=digest(receipts),
        )
    finally:
        if store is not None:
            store.id_factory = previous_factory
