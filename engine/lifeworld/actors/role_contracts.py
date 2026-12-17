"""Engine role protocols; personality never grants business capabilities."""

from worldengine_sdk.roles import USER_DIALOGUE_OUTCOMES

from .authority import (
    ActorAuthorityError,
    ActorRoleAuthorityCeiling,
)


def role_authority_contract(role):
    if role != "principal":
        raise ValueError(
            "Only the principal has a built-in non-acting protocol ceiling"
        )
    return {
        "subject_scope": "self",
        "capabilities": [],
        "fulfillment_modes": ["keeps_promises"],
        "outcomes": [
            {
                "outcome_id": outcome,
                "claim": {
                    "effect_type": "none",
                    "subject_scope": ["self"],
                    "resource_pattern": "",
                    "allowed_fulfillments": ["none"],
                    "backing_intent_capability": None,
                },
                "domain_intents": [],
            }
            for outcome in USER_DIALOGUE_OUTCOMES
        ],
    }


def validate_service_role_authority(
    authority, *, actor_id, ceiling, actions, observations
):
    if set(authority.subject_scope) != {actor_id}:
        raise ActorAuthorityError(
            "Task role authority must act only as its bound actor"
        )
    ActorRoleAuthorityCeiling.from_dict(ceiling).validate_authority(authority)
    from ..authoring.contracts import capability
    from ..authoring.schema import AuthoringError
    from .observation_schema import validate_observation_declarations

    try:
        declarations = validate_observation_declarations(observations)
    except ValueError as error:
        raise ActorAuthorityError(str(error)) from error
    package_views = {}
    for row in declarations:
        resource = "plugin:" + row["instance_id"]
        authority.capability_for(row["view"], resource)
        package_views.setdefault(row["view"], set()).add(resource)

    package_actions = {row["capability"] for row in actions if row.get("instance_id")}
    for grant in authority.capabilities:
        if grant.capability in package_actions:
            # The Task assembly validates the exact installed package instance,
            # input schema and publisher's Actor caller grant before use.
            continue
        if grant.capability in package_views:
            if not set(grant.resource_scope) <= package_views[grant.capability]:
                raise ActorAuthorityError(
                    "Package query authority must name only its exact declared observation instances"
                )
            # Runtime registration still checks the installed query contract,
            # caller identity/policy, publisher grant and read-only projection.
            continue
        try:
            capability(grant.capability, kind="command")
        except AuthoringError as error:
            raise ActorAuthorityError(
                f"Task role capability is not a public command, declared package action or observation: {grant.capability}"
            ) from error


def validate_principal_authority(authority, *, actor_id, actions, observations):
    """The user acts only as themselves through explicitly published interfaces.

    Dialogue has no claimed business effect. Actual effects require an exact
    package action, a Task grant and the publisher's actor/policy grant. Package
    owners still enforce identity, lifecycle and resource-level preconditions.
    """
    from .authority import ActorAuthorityContract
    from .business_actions import validate_action_authority
    from .observation_schema import validate_observation_declarations

    declarations = validate_observation_declarations(observations)
    capabilities = {}
    for action in actions:
        if not action.get("instance_id"):
            raise ActorAuthorityError("Principal actions require an exact package instance")
        resource = "plugin:" + action["instance_id"]
        if action["resource_ref"] != resource:
            raise ActorAuthorityError("Principal action resource must match its exact package instance")
        capabilities.setdefault(action["capability"], set()).add(resource)
    for row in declarations:
        capabilities.setdefault(row["view"], set()).add("plugin:" + row["instance_id"])
    contract = role_authority_contract("principal")
    contract["capabilities"] = [
        {"capability": name, "resource_scope": sorted(resources)}
        for name, resources in sorted(capabilities.items())
    ]
    from copy import deepcopy

    for action in actions:
        outcome = deepcopy(contract["outcomes"][0])
        outcome["outcome_id"] = "principal_action." + action["id"]
        outcome["domain_intents"] = [action["capability"]]
        contract["outcomes"].append(outcome)
    ActorAuthorityContract.from_dict(contract).validate_authority(authority, actor_id=actor_id)
    validate_action_authority(actions, authority)
    for row in declarations:
        authority.capability_for(row["view"], "plugin:" + row["instance_id"])
