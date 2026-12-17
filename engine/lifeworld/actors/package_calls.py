"""Actor decisions mix explicit package targets and canonical commands atomically."""

from dataclasses import replace
from .observation_schema import validate_observation_declarations

from worldengine_sdk import PluginError
from ..apps.kernel_protocol import CapabilityDenied
from ..kernel import CommandRejected


def actor_kernel_port(context, registration):
    """Use the same role and organization binding for commands and queries."""
    from ..apps.kernel_protocol import KernelPort

    actor = registration.actor
    organization_ref = actor.attributes.get("organization_ref", "")
    institution_refs = actor.attributes.get("institution_refs", ())
    if (
        not isinstance(organization_ref, str)
        or organization_ref != organization_ref.strip()
        or not isinstance(institution_refs, (list, tuple))
        or any(
            not isinstance(ref, str) or not ref or ref != ref.strip()
            for ref in institution_refs
        )
    ):
        raise ValueError("invalid participant organization binding")
    binding = {}
    if organization_ref:
        binding = {
            "mode": "provider_portal",
            "operator_ref": organization_ref,
            "actor_delegation": organization_ref,
            "institution_refs": list(institution_refs),
            "provider_scope": {
                "organization_refs": [],
                "organization_kinds": [],
                "institution_refs": [],
            },
            "configuration": {},
        }
    return KernelPort(
        context.kernel, registration.permissions, actor.actor_id, binding=binding
    )


def submit_actor_intents(
    context,
    registration,
    port,
    intents,
    decision_id,
    *,
    active_constraints=None,
    finalize=None,
):
    batch, grants = port.prepare(
        intents, idempotency_key=decision_id, request_id=decision_id
    )
    actor_id, policy_id = (
        registration.actor.actor_id,
        registration.policy.manifest.policy_id,
    )
    steps = []
    for intent, grant in zip(batch.intents, grants):
        if intent.instance_id:
            if (
                intent.resource_ref != "plugin:" + intent.instance_id
                or not context.has_system("plugins")
            ):
                raise CapabilityDenied(
                    "package intent must name its exact installed instance"
                )
            runtime = context.get_system("plugins").instances.get(intent.instance_id)
            if runtime is None:
                raise CapabilityDenied("package intent target is not installed")
            try:
                runtime.authorize_actor(
                    intent.capability, actor_id, policy_id, "command"
                )
                runtime.actor_contract(intent.capability, "command").validate_input(
                    intent.payload
                )
            except (PluginError, ValueError) as exc:
                raise CapabilityDenied(str(exc)) from exc
            steps.append((intent, runtime, None))
        else:
            try:
                command = context.kernel.command_envelopes(
                    replace(batch, intents=(intent,)), (grant,)
                )[0]
            except CommandRejected as exc:
                from ..apps.kernel_protocol import KernelResult

                return KernelResult(False, {"message": str(exc)}, decision_id, exc.code)
            steps.append((intent, None, command))

    def execute(transaction):
        from .operation_guard import OperationGuard

        constraints = (
            registration.state["active_constraints"]
            if active_constraints is None
            else active_constraints
        )

        guard = OperationGuard(constraints, actor_id)

        results = {}
        for intent, runtime, command in steps:
            if runtime is None:
                guard(intent)
                output = transaction.command(command)
            else:
                try:
                    output = runtime.invoke_actor_command(
                        intent.capability,
                        intent.payload,
                        actor_id=actor_id,
                        policy_id=policy_id,
                        transaction=transaction,
                        request_id=decision_id,
                        idempotency_key=intent.intent_id,
                        operation_guard=guard,
                    )
                except PluginError as exc:
                    raise CommandRejected(exc.code, exc.message) from exc
            results.update(output)
        if finalize is not None:
            transaction.write_started = True
            finalize(transaction.commit_seq, transaction.preview_result(results))
        return results

    return context.kernel.execute_transaction(
        execute,
        request_id=decision_id,
        receipt_key=f"{batch.source_app_id}:{decision_id}",
    )


def actor_package(context, actor, policy_id, permissions, instance_id, name, kind):
    """Resolve a declared operation without borrowing the signed-in resident."""
    actor.authority.capability_for(name, "plugin:" + instance_id)
    permissions.kernel_grant_for(name, "plugin:" + instance_id)
    if not context.has_system("plugins"):
        raise CapabilityDenied("Actor package target is not installed")
    runtime = context.get_system("plugins").instances.get(instance_id)
    if runtime is None:
        raise CapabilityDenied("Actor package target is not installed")
    runtime.authorize_actor(name, actor.actor_id, policy_id, kind)
    return runtime


def observation_declarations(actor):
    return validate_observation_declarations(
        actor.attributes.get("package_observations", [])
    )


def validate_actor_packages(context, actor, manifest, permissions, state):
    from ..authoring.expressions import check_binding
    from ..authoring.schema import object_schema
    from .business_actions import validate_business_actions, validate_action_authority

    for row in observation_declarations(actor):
        runtime = actor_package(
            context,
            actor,
            manifest.policy_id,
            permissions,
            row["instance_id"],
            row["view"],
            "query",
        )
        contract = runtime.actor_contract(row["view"], "query")
        if row["payload"] is not None:
            contract.validate_input(row["payload"])
    actions = validate_business_actions(
        (state or {}).get("scenario", {}).get("business_actions", [])
    )
    validate_action_authority(actions, actor.authority)
    for action in actions:
        if not action.get("instance_id"):
            continue
        runtime = actor_package(
            context,
            actor,
            manifest.policy_id,
            permissions,
            action["instance_id"],
            action["capability"],
            "command",
        )
        check_binding(
            action["payload"],
            runtime.actor_contract(action["capability"], "command").input_schema,
            {
                "input": action["input_schema"],
                "actor": object_schema(
                    {"id": {"type": "string"}, "organization_ref": {"type": "string"}},
                    ["id", "organization_ref"],
                ),
            },
            path=action["id"] + "/payload",
        )


def actor_package_views(context, registration):
    result = {}
    actor = registration.actor
    for row in observation_declarations(actor):
        # Query authority is independent of eager context. Parameterized detail
        # views remain callable through the same role-scoped tool catalogue.
        if row["payload"] is None:
            continue
        runtime = actor_package(
            context,
            actor,
            registration.policy.manifest.policy_id,
            registration.permissions,
            row["instance_id"],
            row["view"],
            "query",
        )
        result[row["id"]] = runtime.observe_actor(
            row["view"],
            row["payload"],
            actor_id=actor.actor_id,
            policy_id=registration.policy.manifest.policy_id,
        )
    return result
