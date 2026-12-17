"""Task-declared, typed business actions for an LLM service Actor.

A model selects a product action and supplies its arguments. It cannot select an
undeclared kernel capability or bypass Task/role/resource authority.
"""

from __future__ import annotations

from copy import deepcopy
import re

from ..apps.kernel_protocol import KernelIntent
from .business_action_schema import validate_business_actions
from ..authoring.contracts import capability
from ..authoring.expressions import check_binding, infer, resolve
from ..authoring.schema import (
    AuthoringError,
    object_schema,
    validate_schema,
    validate_value,
)


def validate_action_authority(actions, authority):
    if not actions:
        return
    allowed = {
        capability
        for outcome in authority.fulfillment_policy.reachable_outcomes
        for capability in outcome.domain_intents
    }
    for action in actions:
        name = action["capability"]
        if name not in allowed or not any(
            row.capability == name for row in authority.capabilities
        ):
            raise AuthoringError(
                "actor_action_not_authorized",
                action["id"],
                "A declared outcome and capability grant must permit this action",
            )
        if type(action["resource_ref"]) is str:
            authority.capability_for(name, action["resource_ref"])


def model_definitions(actions):
    return [
        {
            "id": row["id"],
            "description": row["description"],
            "input_schema": deepcopy(row["input_schema"]),
        }
        for row in actions
    ]


def action_intents(value, *, actions, actor, outcome):
    if type(value) is not list or len(value) > 8:
        raise AuthoringError(
            "invalid_actor_decision", "business_actions", "expected at most 8 actions"
        )
    allowed = set(actor.authority.fulfillment_policy.get(outcome).domain_intents)
    by_id = {row["id"]: row for row in actions}
    intents = []
    for index, row in enumerate(value):
        if (
            type(row) is not dict
            or set(row) != {"id", "arguments"}
            or row["id"] not in by_id
        ):
            raise AuthoringError(
                "undeclared_actor_action",
                f"business_actions/{index}",
                "action must be declared by this Task",
            )
        definition = by_id[row["id"]]
        if definition["capability"] not in allowed:
            raise AuthoringError(
                "invalid_actor_decision",
                "business_actions",
                "business action is not in the selected outcome",
            )
        validate_value(
            row["arguments"],
            definition["input_schema"],
            path=definition["id"] + "/arguments",
        )
        context = {
            "input": row["arguments"],
            "actor": {
                "id": actor.actor_id,
                "organization_ref": actor.attributes.get("organization_ref", ""),
            },
        }
        inputs = resolve(definition["payload"], context)
        name = definition["capability"]
        instance_id = definition.get("instance_id", "")
        if not instance_id:
            capability(name, kind="command").validate_input(inputs)
        resource_ref = resolve(definition["resource_ref"], context)
        actor.authority.capability_for(name, resource_ref)
        # The KernelPort checks every actual payload resource against one grant,
        # resolving group selectors through authoritative domain owners.
        intents.append(
            KernelIntent(name, inputs, resource_ref, instance_id=instance_id)
        )
    return intents
