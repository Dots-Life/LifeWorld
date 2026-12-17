"""Pure schema checks for declared Actor business actions."""

from copy import deepcopy
import re
from ..authoring.contracts import capability
from ..authoring.expressions import check_binding, infer
from ..authoring.schema import AuthoringError, object_schema, validate_schema

MAX_DECLARED_ACTIONS = 128


def validate_business_actions(value):
    if type(value) is not list or len(value) > MAX_DECLARED_ACTIONS:
        raise AuthoringError(
            "invalid_actor_actions",
            "business_actions",
            f"expected at most {MAX_DECLARED_ACTIONS} actions",
        )
    seen = set()
    for action in value:
        if type(action) is not dict or set(action) - {"instance_id"} != {
            "id",
            "description",
            "capability",
            "input_schema",
            "payload",
            "resource_ref",
        }:
            raise AuthoringError(
                "invalid_actor_action",
                "business_actions",
                "declare id, description, capability, input_schema, payload, resource_ref",
            )
        name = action["id"]
        if (
            type(name) is not str
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name)
            or name in seen
            or not action["description"]
        ):
            raise AuthoringError(
                "invalid_actor_action",
                "business_actions",
                "unique action id and description required",
            )
        seen.add(name)
        instance_id = action.get("instance_id", "")
        if "instance_id" in action and (
            type(instance_id) is not str
            or not instance_id.strip()
            or instance_id != instance_id.strip()
            or "*" in instance_id
            or action["resource_ref"] != "plugin:" + instance_id
        ):
            raise AuthoringError(
                "invalid_actor_action",
                name,
                "exact package instance and resource required",
            )
        contract = (
            None if instance_id else capability(action["capability"], kind="command")
        )
        if not instance_id and contract.capability == "communication.message.send":
            raise AuthoringError(
                "invalid_actor_action",
                name,
                "use the service Actor's message response channel",
            )
        validate_schema(action["input_schema"], path=name + "/input_schema")
        if (
            action["input_schema"].get("type") != "object"
            or action["input_schema"].get("additionalProperties", False) is not False
        ):
            raise AuthoringError(
                "invalid_actor_action", name, "model arguments must be a closed object"
            )
        context = {
            "input": action["input_schema"],
            "actor": object_schema(
                {"id": {"type": "string"}, "organization_ref": {"type": "string"}},
                ["id", "organization_ref"],
            ),
        }
        if contract is None:
            # Validate expressions now; the installed publisher owns the schema.
            infer(action["payload"], context, path=name + "/payload")
        else:
            check_binding(
                action["payload"],
                contract.input_schema,
                context,
                path=name + "/payload",
            )
        check_binding(
            action["resource_ref"],
            {"type": "string", "minLength": 1},
            context,
            path=name + "/resource_ref",
        )
    return deepcopy(value)
