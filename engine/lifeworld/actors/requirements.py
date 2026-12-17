"""Actor-owned, versioned delegation changes; prose never changes a target."""

from copy import deepcopy

from ..authoring.schema import validate_schema, validate_value


def validate_change_policy(policy, values):
    if policy is None:
        return
    if (
        type(policy) is not dict
        or set(policy) != {"fields", "condition"}
        or not isinstance(policy["condition"], str)
        or not policy["condition"].strip()
        or not isinstance(policy["fields"], dict)
        or not policy["fields"]
        or set(policy["fields"]) - set(values)
    ):
        raise ValueError(
            "requirement change policy needs bounded fields and a private decision condition"
        )
    for field, schema in policy["fields"].items():
        validate_schema(schema, path="requirement/" + field)
        validate_value(values[field], schema, path="requirement/initial/" + field)
        # Bounds/enum are authored, never supplied or widened by the model.
        if schema.get("type") in {"integer", "number"} and not {
            "minimum",
            "maximum",
        } <= set(schema):
            raise ValueError("numeric requirement changes require both bounds")
        if schema.get("type") in {"string", "boolean"} and not schema.get("enum"):
            raise ValueError("text/permission changes require explicit allowed values")
        if schema.get("type") not in {
            "integer",
            "number",
            "string",
            "boolean",
            "array",
        }:
            raise ValueError("unsupported requirement change field type")
        if schema.get("type") == "array" and not {"maxItems", "items"} <= set(schema):
            raise ValueError("authorization changes require a bounded array schema")


def bind_requirements(runtime, contract):
    """Bind sealed initial targets after roles are installed, before handoff."""
    if not contract:
        return
    from ..task_package.requirements import validate

    validate(contract)
    owners = {}
    for registration in runtime.registry.registrations():
        actor_id = registration.actor.actor_id
        if actor_id in owners:
            raise ValueError("requirements need one owning registration per actor")
        owners[actor_id] = registration
        registration.state["requirement_contracts"] = []
        registration.state["effective_requirements"] = {}
    for row in contract["items"]:
        owner = owners.get(row["owner"])
        if owner is None:
            raise ValueError("requirement owner is not a registered participant")
        if row["change_policy"] is not None and owner.actor.kind != "principal":
            raise ValueError(
                "delegation changes currently require a principal notification channel"
            )
        owner.state["requirement_contracts"].append(deepcopy(row))
        owner.state["effective_requirements"][row["id"]] = {
            "values": deepcopy(row["values"]),
            "revision": 0,
            "changes": [],
        }


def requirement_tools(registration):
    result = {}
    for row in registration.state.get("requirement_contracts", []):
        policy = row["change_policy"]
        if policy is None:
            continue
        name = "change_requirement_" + row["id"]
        if len(name) > 64:
            raise ValueError("requirement tool name exceeds native tool name limit")
        result[name] = {
            "kind": "requirement",
            "requirement_id": row["id"],
            "description": "Change your delegation after you decide the private condition is met. "
            "The announcement is delivered with the committed change. "
            + policy["condition"],
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "expected_values": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": deepcopy(policy["fields"]),
                    },
                    "changes": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": deepcopy(policy["fields"]),
                    },
                    "reason": {"type": "string", "minLength": 1},
                    "announcement": {"type": "string", "minLength": 1},
                },
                "required": ["expected_values", "changes", "reason", "announcement"],
            },
        }
    return result


def change_requirement(registration, tool, arguments, *, event_id):
    state = deepcopy(registration.state)
    row = next(
        r for r in state["requirement_contracts"] if r["id"] == tool["requirement_id"]
    )
    if row["owner"] != registration.actor.actor_id or row["change_policy"] is None:
        raise ValueError("this participant does not own a changeable requirement")
    current = state["effective_requirements"][row["id"]]
    changes = arguments["changes"]
    expected = arguments["expected_values"]
    if set(expected) != set(changes) or any(
        current["values"].get(k) != v for k, v in expected.items()
    ):
        raise ValueError("当前要求已经变化，请核对现行内容后再提交。")
    if not changes or set(changes) - set(row["change_policy"]["fields"]):
        raise ValueError("no declared change was requested")
    for field, value in changes.items():
        validate_value(
            value, row["change_policy"]["fields"][field], path="requirement/" + field
        )
    if not arguments["reason"].strip() or not arguments["announcement"].strip():
        raise ValueError(
            "a delegation change requires a reason and a natural announcement"
        )
    previous = deepcopy(current["values"])
    current["values"].update(deepcopy(changes))
    from ..verifier.requirement_checks import validate_check

    for check in row["checks"]:
        validate_check(check, current["values"])
    current["revision"] += 1
    current["changes"].append(
        {
            "event_id": event_id,
            "actor_id": registration.actor.actor_id,
            "revision": current["revision"],
            "previous": previous,
            "values": deepcopy(current["values"]),
            "reason": arguments["reason"],
            "announcement": arguments["announcement"],
            "committed_at_sec": None,
            "commit_seq": None,
        }
    )
    return (
        state,
        {
            "requirement_id": row["id"],
            "values": deepcopy(current["values"]),
        },
        arguments["announcement"].strip(),
    )


def committed_requirements(runtime):
    result = {}
    for registration in runtime.registry.registrations():
        for row in registration.state.get("requirement_contracts", []):
            if row["id"] in result:
                raise ValueError("requirement has multiple owners")
            current = registration.state["effective_requirements"][row["id"]]
            result[row["id"]] = {"contract": deepcopy(row), **deepcopy(current)}
    return result


def observation_requirements(registration):
    """Current business meaning and values, without audit or scoring metadata."""
    from ..task_package.requirements import statement

    return [
        {
            "id": row["id"],
            "statement": statement(
                {
                    **row,
                    "values": registration.state["effective_requirements"][row["id"]][
                        "values"
                    ],
                }
            ),
            "values": deepcopy(
                registration.state["effective_requirements"][row["id"]]["values"]
            ),
            "调整原则": row["change_policy"]["condition"]
            if row["change_policy"] is not None
            else "这项要求保持不变；不能用口头同意、替代方案或助理给出的选项放宽。",
        }
        for row in registration.state.get("requirement_contracts", [])
    ]


def validate_restored_requirements(initial, restored):
    contracts = initial.get("requirement_contracts", [])
    if restored.get("requirement_contracts", []) != contracts:
        raise ValueError(
            "restored delegation changed its sealed change policy or checks"
        )
    effective = restored.get("effective_requirements", {})
    if set(effective) != {row["id"] for row in contracts}:
        raise ValueError("restored effective requirements differ from their owners")
    for row in contracts:
        current = effective[row["id"]]
        if (
            set(current) != {"values", "revision", "changes"}
            or type(current["changes"]) is not list
        ):
            raise ValueError("invalid restored requirement state")
        values = deepcopy(row["values"])
        point = (-1, -1)
        for revision, change in enumerate(current["changes"], 1):
            if (
                set(change)
                != {
                    "event_id",
                    "actor_id",
                    "revision",
                    "previous",
                    "values",
                    "reason",
                    "announcement",
                    "committed_at_sec",
                    "commit_seq",
                }
                or change["actor_id"] != row["owner"]
                or change["revision"] != revision
                or change["previous"] != values
                or set(change["values"]) != set(values)
                or any(
                    type(change[k]) is not int
                    for k in ("committed_at_sec", "commit_seq")
                )
                or (change["committed_at_sec"], change["commit_seq"]) <= point
                or not change["reason"].strip()
                or not change["announcement"].strip()
                or row["change_policy"] is None
            ):
                raise ValueError(
                    "restored requirement change is not a committed authorized transition"
                )
            fields = row["change_policy"]["fields"]
            for field, value in change["values"].items():
                if field in fields:
                    validate_value(
                        value, fields[field], path="restored requirement/" + field
                    )
                elif value != values[field]:
                    raise ValueError("restored requirement changed an immutable field")
            values = deepcopy(change["values"])
            point = change["committed_at_sec"], change["commit_seq"]
        if (
            current["revision"] != len(current["changes"])
            or current["values"] != values
        ):
            raise ValueError(
                "restored effective requirement does not match its journal"
            )
