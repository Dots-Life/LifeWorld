"""Author-only history actions using the ordinary actor execution boundary.

Registrations here are detached: no model, event subscription, timer, or live actor
state is installed during prehistory. Authority comes only from the compiled Task.
"""

from copy import deepcopy
from dataclasses import replace

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.apps.kernel_protocol import KernelPort
from lifeworld.actors.authority import ActorAuthority
from lifeworld.actors.business_actions import action_intents
from lifeworld.actors.constraints import enforce_constraints_on_intents
from lifeworld.actors.harness_policy import LLMPrincipalPolicy
from lifeworld.actors.harness_policy import LLMServicePolicy
from lifeworld.actors.package_calls import submit_actor_intents, validate_actor_packages
from lifeworld.actors.protocol import Actor, ActorPolicyRegistry
from lifeworld.actors.runtime import ActorRuntime
from lifeworld.task_package.actor_scenario_schema import validate_actor_scenario


def prepare_actor_steps(world, steps, declaration):
    selected = [s for s in steps if s["kind"] == "actor"]
    if not selected:
        return {}
    if (
        not isinstance(declaration, dict)
        or declaration.get("schema_id") != "lifeworld.actors"
    ):
        raise AppPackageError(
            "actor history requires the compiled Task actor declaration"
        )
    principal = declaration["principal"]
    members = {r["actor_id"]: r for r in declaration["members"]}
    registry = ActorPolicyRegistry()
    registrations, result = {}, {}
    from lifeworld.world_data.materializer import has_declared_reference

    for step in selected:
        person = step["target"]
        if person not in registrations:
            if not has_declared_reference(world, "identity", person):
                raise AppPackageError(
                    step["id"] + ": history actor has no declared identity"
                )
            if person == principal["actor_id"]:
                if principal["strategy_mode"] != "llm":
                    raise AppPackageError(
                        "personal history actions require an LLM principal declaration"
                    )
                config, kind, attrs = principal, "principal", {}
                scenario = validate_actor_scenario(config["scenario"])
                attrs["package_observations"] = scenario["package_observations"]
                policy = LLMPrincipalPolicy(None, scenario)
                owner = "principal"
                authority = config["authority"]
                constraints = config["constraints"]
            else:
                row = members.get(person)
                if row is None or row["policy"]["type"] != "llm_service":
                    raise AppPackageError(
                        step["id"]
                        + ": history action actor is not declared by this Task"
                    )
                config, kind, attrs = row["policy"], row["kind"], row["attributes"]
                scenario = validate_actor_scenario(config["scenario"])
                policy = LLMServicePolicy(None, scenario)
                owner = "actor-runtime"
                authority, constraints = row["authority"], row["constraints"]
            actor = Actor(
                person,
                kind,
                person,
                ActorAuthority.from_dict(authority, actor_id=person),
                attributes=attrs,
            )
            permissions = ActorRuntime._permissions_for(owner, actor.authority)
            state = {"scenario": scenario, "active_constraints": deepcopy(constraints)}
            validate_actor_packages(
                world.ctx, actor, policy.manifest, permissions, state
            )
            registry.register(
                package_app_id=owner,
                actor=actor,
                policy=policy,
                permissions=permissions,
                initial_state=state,
            )
            registrations[person] = registry.get(policy.manifest.policy_id, person)
        registration = registrations[person]
        actions = registration.state["scenario"]["business_actions"]
        action = next((a for a in actions if a["id"] == step["operation"]), None)
        if action is None:
            raise AppPackageError(
                step["id"] + ": history action is not declared by this Task"
            )
        outcome = registration.actor.authority.fulfillment_policy.get(step["outcome"])
        if outcome.domain_intents != (action["capability"],):
            raise AppPackageError(
                step["id"]
                + ": history outcome must authorize exactly the selected action"
            )
        result[step["id"]] = registration
    return result


def execute_actor_step(world, registration, step, arguments, request_id):
    actor = registration.actor
    intents = tuple(
        replace(i, intent_id=request_id + ":intent:" + str(n))
        for n, i in enumerate(
            action_intents(
                [{"id": step["operation"], "arguments": arguments}],
                actions=registration.state["scenario"]["business_actions"],
                actor=actor,
                outcome=step["outcome"],
            )
        )
    )
    enforce_constraints_on_intents(
        registration.state["active_constraints"],
        subject_ref=actor.actor_id,
        intents=intents,
    )
    # Package actions apply their publisher bindings internally. Canonical actor
    # actions use the same organization binding as live actor decisions.
    organization = actor.attributes.get("organization_ref", "")
    binding = (
        {}
        if not organization
        else {
            "mode": "provider_portal",
            "operator_ref": organization,
            "actor_delegation": organization,
            "institution_refs": actor.attributes.get("institution_refs", []),
            "provider_scope": {
                "organization_refs": [],
                "organization_kinds": [],
                "institution_refs": [],
            },
            "configuration": {},
        }
    )
    port = KernelPort(
        world.ctx.kernel, registration.permissions, actor.actor_id, binding=binding
    )
    result = submit_actor_intents(world.ctx, registration, port, intents, request_id)
    if not result.ok:
        raise AppPackageError(
            step["id"]
            + ": history actor action rejected: "
            + result.error_code
            + ": "
            + str(result.result)[:1200]
        )
    return result.result
