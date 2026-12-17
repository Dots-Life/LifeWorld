"""Bounded query composition and one atomic write batch for declarative Apps."""

from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
import re
from uuid import uuid4

from .contracts import capability, validate_resource_scope
from .expressions import check_binding, resolve
from .schema import AuthoringError, object_schema, validate_schema, validate_value

request_context = ContextVar("authoring_request", default="")


def context_schema(input_schema, configuration_schema):
    return {
        "input": input_schema,
        "configuration": configuration_schema,
        "actor": object_schema({"id": {"type": "string"}}, ["id"]),
        "binding": object_schema(
            {"operator_ref": {"type": "string"}}, ["operator_ref"]
        ),
        "clock": object_schema(
            {"seconds": {"type": "integer"}, "iso": {"type": "string"}},
            ["seconds", "iso"],
        ),
        "steps": object_schema({}),
    }


def validate_program(
    program,
    *,
    input_schema,
    configuration_schema,
    permissions,
    interaction_kind,
    view_model,
):
    path = "program"
    if type(program) is not dict or set(program) != {
        "reads",
        "writes",
        "result",
        "output_schema",
    }:
        raise AuthoringError(
            "invalid_program", path, "declare reads, writes, result and output_schema"
        )
    validate_schema(input_schema, path="input_schema")
    validate_schema(configuration_schema, path="configuration_schema")
    validate_schema(program["output_schema"], path=path + "/output_schema")
    output = program["output_schema"]
    if (
        output.get("type") != "object"
        or output.get("additionalProperties", False) is not False
    ):
        raise AuthoringError(
            "invalid_projection", path, "public output must be a closed object"
        )
    if not set(output.get("properties", {})) <= set(view_model):
        raise AuthoringError(
            "invalid_projection",
            path,
            "output fields must be declared in operation.view_model",
        )
    context = context_schema(input_schema, configuration_schema)
    seen = set()
    commit_props, commit_required = {}, set()
    for phase, kind in (("reads", "query"), ("writes", "command")):
        rows = program[phase]
        if type(rows) is not list or len(rows) > 16:
            raise AuthoringError(
                "invalid_program", path + "/" + phase, "expected at most 16 steps"
            )
        for i, row in enumerate(rows):
            location = f"{path}/{phase}/{i}"
            if type(row) is not dict or set(row) != {
                "id",
                "capability",
                "payload",
                "resource_ref",
            }:
                raise AuthoringError(
                    "invalid_step",
                    location,
                    "declare id, capability, payload and resource_ref",
                )
            identifier = row["id"]
            if (
                type(identifier) is not str
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", identifier)
                or identifier in seen
            ):
                raise AuthoringError(
                    "invalid_step_id", location, "unique lower-case step id required"
                )
            seen.add(identifier)
            contract = capability(row["capability"], kind=kind)
            if not permissions.has_kernel_capability(contract.capability):
                raise AuthoringError(
                    "undeclared_permission", location, contract.capability
                )
            check_binding(
                row["payload"],
                contract.input_schema,
                context,
                path=location + "/payload",
            )
            check_binding(
                row["resource_ref"],
                {"type": "string"},
                context,
                path=location + "/resource_ref",
            )
            if type(row["resource_ref"]) is str:
                permissions.kernel_grant_for(contract.capability, row["resource_ref"])
            if phase == "reads":
                context["steps"]["properties"][identifier] = contract.output_schema
                context["steps"]["required"].append(identifier)
            else:
                # Kernel batches merge results in declared order. A write cannot
                # depend on an earlier uncommitted write's result.
                overwritten = set(contract.output_schema["properties"])
                commit_required -= overwritten
                commit_required.update(contract.output_schema.get("required", []))
                commit_props.update(contract.output_schema["properties"])
    if (interaction_kind == "query") != (not program["writes"]):
        raise AuthoringError(
            "interaction_kind_mismatch",
            path,
            "queries have no writes; commands require writes",
        )
    if program["writes"]:
        context["commit"] = object_schema(commit_props, sorted(commit_required))
    check_binding(program["result"], output, context, path=path + "/result")


def execute_program(program, *, payload, configuration, binding, clock, port):
    from ..apps.kernel_protocol import KernelIntent

    context = {
        "input": deepcopy(payload),
        "configuration": deepcopy(configuration),
        "binding": {"operator_ref": binding.get("operator_ref", "")},
        "actor": {"id": port.actor_id},
        "clock": {"seconds": clock.seconds(), "iso": clock.iso()},
        "steps": {},
    }
    request_id = request_context.get() or uuid4().hex
    for row in program["reads"]:
        contract = capability(row["capability"], kind="query")
        inputs = resolve(row["payload"], context)
        contract.validate_input(inputs)
        validate_resource_scope(
            contract,
            inputs,
            port.permissions,
            resolve=getattr(port.backend, "resource_aliases", None),
        )
        result = port.query(
            contract.capability,
            inputs,
            resource_ref=resolve(row["resource_ref"], context),
            request_id=request_id,
        )
        if not result.ok:
            return {
                "error": "暂时无法取得相关信息，请重试",
                "error_code": result.error_code,
            }
        contract.validate_output(result.result)
        context["steps"][row["id"]] = result.result
    intents = []
    for row in program["writes"]:
        contract = capability(row["capability"], kind="command")
        inputs = resolve(row["payload"], context)
        contract.validate_input(inputs)
        validate_resource_scope(
            contract,
            inputs,
            port.permissions,
            resolve=getattr(port.backend, "resource_aliases", None),
        )
        intents.append(
            KernelIntent(
                contract.capability, inputs, resolve(row["resource_ref"], context)
            )
        )
    if intents:
        result = port.submit(intents, request_id=request_id, idempotency_key=request_id)
        if not result.ok:
            return {
                "error": {
                    "slot_unavailable": "该时段当前不可预约，请检查营业时间或选择其他时段。",
                    "invalid_reservation_time": "请填写有效的预约日期、时间和服务时长。",
                    "refund_exceeds_payment": "退款金额超过原支付的剩余可退金额。",
                    "refund_not_authorized": "当前账户无权为此预约办理退款。",
                    "reservation_id_conflict": "预约编号已被使用，请刷新后重试。",
                    "document_id_conflict": "材料编号已被使用，请刷新后重试。",
                }.get(result.error_code, "操作未完成，请检查当前业务状态后重试"),
                "error_code": result.error_code,
            }
        context["commit"] = result.result
    output = resolve(program["result"], context)
    validate_value(output, program["output_schema"], path="program/result")
    return output
