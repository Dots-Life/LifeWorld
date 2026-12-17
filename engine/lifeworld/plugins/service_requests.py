"""Durable at-least-once requests between independently committing services.

The sender outbox, receiver deduplication receipt and sender acknowledgement are
separate commits. Losing a response leaves the original request pending; replay
returns the receiver's committed receipt without repeating its business effects.
"""

from copy import deepcopy
import hashlib
import json

from worldengine_sdk import PluginError, Request
from lifeworld.apps.kernel_protocol import (
    AppPermissionProfile,
    AppPeerGrant,
    KernelCapabilityGrant,
)
from lifeworld.authoring.schema import validate_value
from lifeworld.kernel.registry import CommandRejected
from lifeworld.kernel.component_faults import ComponentUnavailable
from .operation_authority import authority_record


def _fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def _ceilings(rows):
    return tuple(
        (
            AppPermissionProfile(
                row["permissions"]["app_id"],
                tuple(
                    KernelCapabilityGrant(
                        grant["capability"],
                        tuple(grant["resources"]),
                        grant["constraints"],
                    )
                    for grant in row["permissions"]["kernel"]
                ),
                tuple(
                    AppPeerGrant(grant["target_app_id"], tuple(grant["operations"]))
                    for grant in row["permissions"]["peers"]
                ),
            ),
            deepcopy(row["binding"]),
        )
        for row in rows
    )


def status(row):
    return deepcopy(
        {
            key: row[key]
            for key in (
                "request_id",
                "key",
                "provider_instance_id",
                "operation",
                "status",
                "result",
                "error",
                "submitted_commit_seq",
                "receiver_commit_seq",
            )
        }
    )


def submit(context, alias, payload, *, key, response_handler="", provider_instance_id=None):
    context.require_transaction()
    if not isinstance(key, str) or not key.strip() or len(key) > 256:
        raise PluginError(
            "request_key_required",
            "service requests require a nonempty business key of at most 256 characters",
        )
    if response_handler and response_handler not in context.runtime.plugin.responses:
        raise PluginError("unknown_response_handler", response_handler)
    target = context.runtime.host.instances[
        context.service_instance(alias, instance_id=provider_instance_id)
    ]
    required = context.runtime.service_requirements[alias]
    if required["kind"] != "command":
        raise PluginError(
            "invalid_service_request", "requests must target a command service"
        )
    operation = required["operation"]
    context.authorize_peer(target, operation, "command", asynchronous=True)
    validate_value(payload, required["input_schema"], path=operation + "/input")
    identity = json.dumps([context.actor_id, alias, key])
    fingerprint = _fingerprint(
        [target.instance_id, operation, payload, response_handler]
    )
    for row in context.runtime.state["service_outbox"].values():
        if row["identity"] == identity:
            if row["fingerprint"] != fingerprint:
                raise PluginError(
                    "idempotency_conflict",
                    "service request key was already used with different input",
                )
            return status(row)
    guard = context._operation_guard
    guard_ref = guard.bind(context) if guard is not None else None
    request_id = context.new_id("request")
    row = dict(
        request_id=request_id,
        identity=identity,
        key=key,
        alias=alias,
        fingerprint=fingerprint,
        provider_instance_id=target.instance_id,
        operation=operation,
        payload=deepcopy(payload),
        response_handler=response_handler,
        actor_id=context.actor_id,
        app_id=context.app_id,
        actor_policy_id=context._actor_policy_id,
        operation_ceilings=[
            authority_record(permissions, binding)
            for permissions, binding in context._operation_ceilings
        ],
        operation_guard=guard_ref,
        status="pending",
        result={},
        error={},
        submitted_commit_seq=context._transaction.commit_seq,
        receiver_commit_seq=-1,
    )
    context._apply_changes(
        [dict(path=["service_outbox", request_id], operation="set", value=row)]
    )
    return status(row)


def read(context, request_id):
    row = context.runtime.state["service_outbox"].get(request_id)
    if row is None:
        raise PluginError("service_request_not_found", request_id)
    return status(row)


def invocation(context, row):
    """Install the host-captured authority; request payloads cannot replace it."""
    context._actor_policy_id = row["actor_policy_id"]
    context._operation_ceilings += _ceilings(row["operation_ceilings"])
    if row["operation_guard"] is not None:
        from lifeworld.actors.operation_guard import OperationGuard

        context._operation_guard = OperationGuard.restore(
            row["operation_guard"], context
        )


def receive(source, row):
    """Commit a receiver result; callable separately for recovery verification."""
    from .context import PluginContext

    target = source.host.instances[row["provider_instance_id"]]
    request_id = row["request_id"]
    fingerprint = _fingerprint(
        [source.instance_id, row["actor_id"], row["operation"], row["payload"]]
    )
    with source.world.kernel._write_lock:
        existing = target.state["service_inbox"].get(request_id)
        if existing is not None:
            if existing["fingerprint"] != fingerprint:
                raise PluginError("service_receipt_conflict", request_id)
            return deepcopy(existing)

        def receipt(transaction, output, error):
            return dict(
                request_id=request_id,
                source_instance_id=source.instance_id,
                provider_instance_id=target.instance_id,
                operation=row["operation"],
                fingerprint=fingerprint,
                result=deepcopy(output),
                error=deepcopy(error),
                status="rejected" if error else "accepted",
                commit_seq=transaction.commit_seq,
            )

        def perform(transaction):
            caller = PluginContext(
                source,
                actor_id=row["actor_id"],
                app_id=row["app_id"],
                request_id=request_id,
                transaction=transaction,
            )
            invocation(caller, row)
            caller.authorize_peer(
                target, row["operation"], "command", asynchronous=True
            )
            target._check_identity(
                row["actor_id"], row["app_id"], caller_instance_id=source.instance_id
            )
            spec = target.plugin.commands[row["operation"]]
            validate_value(
                row["payload"], spec.input_schema, path=row["operation"] + "/input"
            )
            context = PluginContext(
                target,
                actor_id=row["actor_id"],
                app_id=row["app_id"],
                request_id=request_id,
                transaction=transaction,
                caller_instance_id=source.instance_id,
            )
            invocation(context, row)
            output = target._call(
                spec,
                context,
                Request(
                    row["operation"],
                    deepcopy(row["payload"]),
                    row["actor_id"],
                    request_id,
                    row["key"],
                ),
                row["operation"],
            )
            result = receipt(transaction, output, {})
            context._apply_changes(
                [
                    dict(
                        path=["service_inbox", request_id],
                        operation="set",
                        value=result,
                    )
                ]
            )
            return result

        def execute(transaction):
            try:
                return perform(transaction)
            except PluginError as exc:
                raise CommandRejected(exc.code, str(exc)) from exc

        result = source.world.kernel.execute_transaction(
            execute, request_id=request_id + ":receive"
        )
        if result.ok:
            return deepcopy(result.result)
        source.world.kernel.ensure_healthy()
        if result.result.get("failure_kind") == "component_fault":
            raise ComponentUnavailable(
                result.result["instance_id"], result.result["incident_id"]
            )

        def reject(transaction):
            context = PluginContext(
                target, transaction=transaction, request_id=request_id
            )
            rejected = receipt(
                transaction,
                {},
                dict(code=result.error_code, message=result.result["message"]),
            )
            context._apply_changes(
                [
                    dict(
                        path=["service_inbox", request_id],
                        operation="set",
                        value=rejected,
                    )
                ]
            )
            return rejected

        rejected = source.world.kernel.execute_transaction(
            reject, request_id=request_id + ":reject"
        )
        source.world.kernel.ensure_healthy()
        if not rejected.ok:
            raise PluginError(rejected.error_code, rejected.result["message"])
        return deepcopy(rejected.result)


def acknowledge(source, row, receipt):
    # Dispatchers can both capture the same pending row before either receives
    # its reply. Check the current outbox under the commit lock, before opening
    # a transaction with the request's stable acknowledgement identity.
    with source.world.kernel._write_lock:
        return _acknowledge(source, row, receipt)


def _acknowledge(source, row, receipt):
    from .context import PluginContext

    provider = source.host.instances[row["provider_instance_id"]]
    if receipt != provider.state["service_inbox"].get(row["request_id"]):
        raise PluginError("uncommitted_service_receipt", row["request_id"])
    current = source.state["service_outbox"][row["request_id"]]
    if current["status"] != "pending":
        return status(current)

    def execute(transaction):
        current = source.state["service_outbox"][row["request_id"]]
        context = PluginContext(
            source, transaction=transaction, request_id=row["request_id"]
        )
        updated = {
            **current,
            "status": receipt["status"],
            "result": receipt["result"],
            "error": receipt["error"],
            "receiver_commit_seq": receipt["commit_seq"],
        }
        changes = [
            dict(
                path=["service_outbox", row["request_id"]],
                operation="set",
                value=updated,
            )
        ]
        if row["response_handler"]:
            delivery = dict(
                kind="response",
                handler=row["response_handler"],
                payload=deepcopy(updated),
                key="response:" + row["request_id"],
            )
            changes.append(
                dict(
                    path=["pending"],
                    operation="set",
                    value=[*source.state["pending"], delivery],
                )
            )
        context._apply_changes(changes)
        return status(updated)

    result = source.world.kernel.execute_transaction(
        execute, request_id=row["request_id"] + ":acknowledge"
    )
    source.world.kernel.ensure_healthy()
    if not result.ok:
        raise PluginError(result.error_code, result.result["message"])
    return result.result


def dispatch(source, *, limit=100):
    with source.world.kernel._write_lock:
        rows = [
            deepcopy(row)
            for row in source.state["service_outbox"].values()
            if row["status"] == "pending"
        ][:limit]
    count = 0
    for row in rows:
        try:
            acknowledge(source, row, receive(source, row))
            count += 1
        except ComponentUnavailable:
            # The request remains pending. A program fault is not a refusal,
            # and cannot authorize the sender to release funds or compensate.
            continue
    return count


def validate_restored_requests(host):
    """Cross-check saved queues after every installed state owner is restored."""
    from .service_contracts import bound_service_instances

    for source in host.instances.values():
        for key, row in source.state["service_outbox"].items():
            required = source.service_requirements.get(row["alias"])
            target = host.instances.get(row["provider_instance_id"])
            if (
                target is None
                or required is None
                or key != row["request_id"]
                or required["kind"] != "command"
                or required["operation"] != row["operation"]
                or target.instance_id not in bound_service_instances(
                    source.service_requirements, source.binding["service_bindings"], row["alias"]
                )
                or row["status"] not in {"pending", "accepted", "rejected"}
                or row["identity"]
                != json.dumps([row["actor_id"], row["alias"], row["key"]])
                or row["fingerprint"]
                != _fingerprint(
                    [
                        target.instance_id,
                        row["operation"],
                        row["payload"],
                        row["response_handler"],
                    ]
                )
                or (
                    row["response_handler"]
                    and row["response_handler"] not in source.plugin.responses
                )
            ):
                raise ValueError("Plugin snapshot contains an invalid service request")
            validate_value(
                row["payload"], required["input_schema"], path="service_request/input"
            )
            _ceilings(row["operation_ceilings"])
            guard = row["operation_guard"]
            if guard is not None and (
                guard["instance_id"] not in host.instances
                or guard["key"]
                not in host.instances[guard["instance_id"]].state["delegated_authority"]
            ):
                raise ValueError("Plugin snapshot lost delegated request authority")
            if (
                guard is not None
                and host.instances[guard["instance_id"]].state["delegated_authority"][
                    guard["key"]
                ]["subject_ref"]
                != row["actor_id"]
            ):
                raise ValueError(
                    "Plugin snapshot request cannot replace the delegated subject"
                )
            receipt = target.state["service_inbox"].get(key)
            if row["status"] == "pending":
                if row["result"] or row["error"] or row["receiver_commit_seq"] != -1:
                    raise ValueError(
                        "Pending service request cannot contain a delivered result"
                    )
            elif (
                receipt is None
                or any(
                    row[field] != receipt[field]
                    for field in ("status", "result", "error")
                )
                or row["receiver_commit_seq"] != receipt["commit_seq"]
            ):
                raise ValueError(
                    "Plugin snapshot response disagrees with receiver receipt"
                )
            if row["status"] == "accepted":
                validate_value(
                    row["result"],
                    required["output_schema"],
                    path="service_request/output",
                )
        for key, receipt in source.state["service_inbox"].items():
            sender = host.instances.get(receipt["source_instance_id"])
            request = (
                None if sender is None else sender.state["service_outbox"].get(key)
            )
            if (
                request is None
                or request["provider_instance_id"] != source.instance_id
                or receipt["provider_instance_id"] != source.instance_id
                or receipt["request_id"] != key
                or receipt["operation"] != request["operation"]
                or receipt["fingerprint"]
                != _fingerprint(
                    [
                        sender.instance_id,
                        request["actor_id"],
                        request["operation"],
                        request["payload"],
                    ]
                )
            ):
                raise ValueError(
                    "Plugin snapshot contains an orphan or altered service receipt"
                )
            if (
                receipt["status"] not in {"accepted", "rejected"}
                or type(receipt["commit_seq"]) is not int
                or receipt["commit_seq"] <= request["submitted_commit_seq"]
            ):
                raise ValueError(
                    "Plugin snapshot service receipt has invalid status or commit"
                )
            if receipt["status"] == "accepted":
                if receipt["error"]:
                    raise ValueError(
                        "Accepted service receipt cannot contain a rejection"
                    )
                validate_value(
                    receipt["result"],
                    source.service_exports[receipt["operation"]]["output_schema"],
                    path="service_receipt/output",
                )
            elif (
                receipt["result"]
                or set(receipt["error"]) != {"code", "message"}
                or any(
                    type(value) is not str or not value
                    for value in receipt["error"].values()
                )
            ):
                raise ValueError("Rejected service receipt requires an explicit error")
