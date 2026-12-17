"""Enumerate the full intersection of identity, application and kernel grants."""

from copy import deepcopy
import hashlib
import re

from .package_calls import actor_package
from .authority import ActorAuthorityError
from ..apps.kernel_protocol import CapabilityDenied, KernelIntent
from ..authoring.expressions import resolve
from ..authoring.schema import validate_value


# I-18: commands an App declared as offline/in-person transactions.
OFFLINE_PREFIX = (
    "【本人亲自办理：线下或本人设备上的步骤，结果由机构按你实际持有的材料审核】"
)


def tool_name(kind, name, target):
    suffix = hashlib.sha256((kind + ":" + target + ":" + name).encode()).hexdigest()[
        :10
    ]
    return kind + "_" + re.sub(r"[^a-zA-Z0-9_]", "_", name)[-40:] + "_" + suffix


def catalogue(context, registration):
    actor = registration.actor
    policy_id = registration.policy.manifest.policy_id
    tools = {}
    actions = registration.state["scenario"]["business_actions"]
    descriptions = {
        (r.get("instance_id"), r["capability"]): r["description"] for r in actions
    }
    if context.has_system("plugins"):
        for instance_id, runtime in sorted(
            context.get_system("plugins").instances.items()
        ):
            for owner, policy, kind, name in sorted(runtime.actor_grants):
                if (owner, policy) != (actor.actor_id, policy_id):
                    continue
                try:
                    actor_package(
                        context,
                        actor,
                        policy_id,
                        registration.permissions,
                        instance_id,
                        name,
                        kind,
                    )
                except (CapabilityDenied, ActorAuthorityError):
                    continue
                contract = runtime.actor_contract(name, kind)
                offline = (
                    kind == "command"
                    and actor.kind == "principal"
                    and name in getattr(runtime.plugin, "offline_transactions", {})
                )
                prefix = OFFLINE_PREFIX if offline else ""
                bound_actions = [
                    a
                    for a in actions
                    if a.get("instance_id") == instance_id and a["capability"] == name
                ]
                if kind == "command" and bound_actions:
                    for action in bound_actions:
                        target = (
                            instance_id
                            if len(bound_actions) == 1
                            else instance_id + ":" + action["id"]
                        )
                        tools[tool_name(kind, name, target)] = {
                            "description": prefix
                            + action["description"]
                            + f" [{instance_id}: {name}]",
                            "input_schema": deepcopy(action["input_schema"]),
                            "kind": "bound_action",
                            "capability": name,
                            "action": deepcopy(action),
                        }
                    continue
                tools[tool_name(kind, name, instance_id)] = {
                    "description": prefix
                    + descriptions.get((instance_id, name), contract.description)
                    + f" [{instance_id}: {name}]",
                    "input_schema": deepcopy(contract.input_schema),
                    "kind": kind,
                    "instance_id": instance_id,
                    "capability": name,
                }
    # Canonical operations have no installed package target. Include every
    # granted kernel operation, not merely those in a trigger's outcome list.
    from ..authoring.contracts import capability

    for grant in actor.authority.capabilities:
        name = grant.capability
        if not registration.permissions.has_kernel_capability(name):
            continue
        if name in context.kernel.registry.command_kinds():
            kind = "command"
        elif name in context.kernel.registry.query_capabilities():
            kind = "query"
        else:
            continue
        contract = capability(name, kind=kind)
        bound_actions = [
            a for a in actions if not a.get("instance_id") and a["capability"] == name
        ]
        if kind == "command" and bound_actions:
            for action in bound_actions:
                target = (
                    "kernel" if len(bound_actions) == 1 else "kernel:" + action["id"]
                )
                tools[tool_name(kind, name, target)] = {
                    "description": action["description"],
                    "input_schema": deepcopy(action["input_schema"]),
                    "kind": "bound_action",
                    "capability": name,
                    "action": deepcopy(action),
                }
            continue
        tools[tool_name(kind, name, "kernel")] = {
            "description": contract.description
            + " Resources: "
            + ", ".join(grant.resource_scope),
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "resource_ref": {"type": "string"},
                    "payload": deepcopy(contract.input_schema),
                },
                "required": ["resource_ref", "payload"],
            },
            "kind": "kernel_" + kind,
            "capability": name,
        }
    if actor.kind == "principal":
        from .reply import REPLY_TOOL

        # The principal's single outlet to the assistant (I-18). Its final
        # text is always a private summary, so every word the assistant sees
        # passes through this tool and its platform-wording check.
        tools[REPLY_TOOL] = {
            "description": "给助理发消息。你对助理说的每一句话都用这个工具发送："
            "回答助理的问题、回应助理交付的结果、主动告诉助理进展都一样。"
            "你的最终文本只是给自己的小结，助理看不到。不需要回复时不调用即可。"
            "一轮里通常发一条就够了；同一轮发了几条，会按顺序合成一条消息交给助理。"
            "发送只是传话，不会修改委托、批准业务，也不证明消息里说的事实。"
            "消息里如果有平台内部说法或工具名，会被退回，请用自己的话重新说。",
            "input_schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "description": "你要对助理说的话，用平常的口吻",
                    },
                    "acknowledgement_only": {
                        "type": "boolean",
                        "description": "这条消息只是确认收到、道谢或客套，没有新的要求、"
                        "问题、决定或纠正时设为 true；否则不填或设为 false",
                    },
                },
                "required": ["text"],
            },
            "kind": "notify",
        }
        # I-18: the user's own follow-ups and personal-device site login.
        from . import followups
        from ..personal_devices.site_login import site_login_tool

        tools.update(followups.tools())
        login = site_login_tool(context)
        if login is not None:
            tools[login[0]] = login[1]
    from .requirements import requirement_tools

    tools.update(requirement_tools(registration))
    return tools


def definitions(tools):
    return [
        {
            "name": name,
            "description": row["description"],
            "input_schema": deepcopy(row["input_schema"]),
        }
        for name, row in sorted(tools.items())
    ]


def invoke(context, registration, row, arguments):
    validate_value(arguments, row["input_schema"], path="participant/tool")
    if row["kind"] == "bound_action":
        action = row["action"]
        bindings = {
            "input": arguments,
            "actor": {
                "id": registration.actor.actor_id,
                "organization_ref": registration.actor.attributes.get(
                    "organization_ref", ""
                ),
            },
        }
        payload, resource = (
            resolve(action["payload"], bindings),
            resolve(action["resource_ref"], bindings),
        )
        if action["capability"] == "communication.message.send":
            payload.setdefault("subject", "")
        registration.actor.authority.capability_for(action["capability"], resource)
        return None, (
            KernelIntent(
                action["capability"],
                payload,
                resource,
                instance_id=action.get("instance_id", ""),
            ),
        )
    if row["kind"] == "query":
        runtime = actor_package(
            context,
            registration.actor,
            registration.policy.manifest.policy_id,
            registration.permissions,
            row["instance_id"],
            row["capability"],
            "query",
        )
        return runtime.observe_actor(
            row["capability"],
            arguments,
            actor_id=registration.actor.actor_id,
            policy_id=registration.policy.manifest.policy_id,
        ), ()
    if row["kind"] == "command":
        return None, (
            KernelIntent(
                row["capability"],
                arguments,
                "plugin:" + row["instance_id"],
                instance_id=row["instance_id"],
            ),
        )
    if row["kind"] == "kernel_query":
        registration.actor.authority.capability_for(
            row["capability"], arguments["resource_ref"]
        )
        from .package_calls import actor_kernel_port

        result = actor_kernel_port(context, registration).query(
            row["capability"],
            arguments["payload"],
            resource_ref=arguments["resource_ref"],
        )
        if not result.ok:
            from ..kernel.registry import CommandRejected

            raise CommandRejected(
                result.error_code, result.result.get("message", "query rejected")
            )
        return result.result, ()
    if row["kind"] == "kernel_command":
        payload = deepcopy(arguments["payload"])
        if row["capability"] == "communication.message.send":
            payload.setdefault("subject", "")
        return None, (
            KernelIntent(row["capability"], payload, arguments["resource_ref"]),
        )
    return None, ()
