"""Request-level delivery evidence used to decide whether a run is comparable."""

import hashlib
import json


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _function_outputs(value):
    if not isinstance(value, dict):
        return
    kind = value.get("type")
    if kind in {"function_call", "response.function_call_arguments.done"}:
        yield value
    elif kind in {"response.output_item.added", "response.output_item.done"}:
        yield from _function_outputs(value.get("item"))
    elif kind in {
        "response.created",
        "response.in_progress",
        "response.completed",
        "response.incomplete",
        "response.failed",
    }:
        yield from _function_outputs(value.get("response"))
    elif value.get("object") == "response" and isinstance(value.get("output"), list):
        for item in value["output"]:
            yield from _function_outputs(item)


def _output_rejection_proof(record):
    event = record.get("model_output_rejection")
    error = record.get("error")
    if (
        record.get("state") != "failure"
        or not isinstance(event, dict)
        or event.get("kind") != "model_output_rejected"
        or not isinstance(error, dict)
        or event.get("error") != error
        or error.get("type") != "ModelOutputToolError"
        or error.get("category") != "model_output_tool_rejection"
        or error.get("stage") != "namespace"
        or error.get("code") not in {"undeclared_function", "unexpected_namespace"}
        or event.get("response_mode") not in {"stream", "non_stream"}
        or any(
            event.get(key) != record.get(key)
            for key in ("request_id", "trial", "principal", "model")
        )
    ):
        return None
    if event["response_mode"] == "stream" and (
        record.get("delivery") != "failed" or record.get("terminal") is not False
    ):
        return None
    events = record.get("events")
    if not isinstance(events, list) or event not in events:
        return None
    mapping = event.get("mapping")
    if not isinstance(mapping, dict):
        return None
    names = mapping.get("declared_provider_names")
    aliases = mapping.get("provider_aliases")
    if (
        not isinstance(names, list)
        or not all(isinstance(name, str) and name for name in names)
        or len(set(names)) != len(names)
        or not isinstance(aliases, dict)
        or any(name not in names for name in aliases)
    ):
        return None
    # Bind the proof to the actual provider declaration, not just an error
    # label. Both maintained provider representations expose function tools.
    attempts = record.get("provider_attempts")
    if not isinstance(attempts, list) or not attempts:
        return None
    request = attempts[-1].get("request")
    if not isinstance(request, dict) or not isinstance(request.get("tools"), list):
        return None
    declared = []
    for tool in request["tools"]:
        if not isinstance(tool, dict):
            return None
        if tool.get("type") == "function":
            function = tool.get("function", tool)
            if not isinstance(function, dict) or not isinstance(
                function.get("name"), str
            ):
                return None
            declared.append(function["name"])
    if set(declared) != set(names):
        return None
    name, namespace = error.get("name"), error.get("namespace")
    if not isinstance(name, str) or not name:
        return None
    if error["code"] == "undeclared_function":
        valid = name not in names and namespace in (None, "")
    else:
        valid = isinstance(namespace, str) and bool(namespace)
    if not valid or not any(
        item.get("name") == name and item.get("namespace") == namespace
        for item in _function_outputs(event.get("provider_output"))
    ):
        return None
    return {
        "code": error["code"],
        "event_index": events.index(event),
        "provider_output_sha256": _digest(event["provider_output"]),
        "mapping_sha256": _digest(mapping),
    }


def delivery_receipt(record):
    # Exact input replay, within one principal and native session. A later
    # unrelated success cannot discharge an earlier interrupted conversation.
    raw = record["raw"]
    request_digest = hashlib.sha256(
        json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    receipt = {
        key: record.get(key)
        for key in (
            "request_id",
            "principal",
            "model",
            "started_at",
            "finished_at",
            "state",
            "delivery",
            "terminal",
            "error",
        )
    } | {"request_sha256": request_digest}
    if record.get("controller_call_id"):
        receipt["controller_call_id"] = record["controller_call_id"]
    proof = _output_rejection_proof(record)
    if proof is not None:
        receipt["model_output_rejection"] = proof
    return receipt


def audit_delivery(
    receipts,
    *,
    agent_timed_out=False,
    controller_termination=None,
    participant_terminations=(),
    judge_terminations=(),
):
    rows = sorted(receipts, key=lambda row: row["started_at"])
    judge_calls = [
        row["controller_call_id"]
        for row in rows
        if row["principal"] == "judge" and row.get("controller_call_id")
    ]
    if len(judge_calls) != len(set(judge_calls)):
        raise ValueError("Judge call identity belongs to multiple model requests")
    recovered, rejected, unresolved, cancelled, controller_cancelled = (
        [],
        [],
        [],
        [],
        [],
    )
    model_output_rejections = []
    for index, row in enumerate(rows):
        if row["state"] == "success":
            continue
        if (
            row["principal"] == "judge"
            and row["state"] == "cancelled"
            and row.get("delivery") == "cancelled"
            and (row.get("error") or {}).get("category") == "client_cancelled"
            and row.get("finished_at") is not None
            and any(
                receipt["controller_call_id"] == row.get("controller_call_id")
                and (
                    not receipt["request_id"]
                    or receipt["request_id"] == row["request_id"]
                )
                and receipt["model"] == row.get("model")
                and row["finished_at"] >= receipt["requested_at"]
                and row["started_at"] <= receipt["controller_joined_at"]
                for receipt in judge_terminations
            )
        ):
            controller_cancelled.append(row)
            continue
        if (
            str(row["principal"]).startswith("actor:")
            and row["state"] == "cancelled"
            and row.get("delivery") == "cancelled"
            and (row.get("error") or {}).get("category") == "client_cancelled"
            and row.get("finished_at") is not None
            and any(
                receipt["principal"] == row["principal"]
                and receipt["model"] == row.get("model")
                and row["finished_at"] >= receipt["requested_at"]
                and row["started_at"] <= receipt["controller_joined_at"]
                for receipt in participant_terminations
            )
        ):
            controller_cancelled.append(row)
            continue
        if (
            controller_termination is not None
            and row["principal"] == "agent"
            and row["state"] == "cancelled"
            and row.get("delivery") == "cancelled"
            and (row.get("error") or {}).get("category") == "client_cancelled"
            and row.get("finished_at") is not None
            and row["finished_at"] >= controller_termination["requested_at"]
            and row["started_at"] <= controller_termination["controller_joined_at"]
        ):
            controller_cancelled.append(row)
            continue
        if (
            row["state"] == "cancelled"
            and row["principal"] == "agent"
            and agent_timed_out
        ):
            cancelled.append(row)
            continue
        error = row.get("error")
        proof = row.get("model_output_rejection")
        if (
            row["principal"] == "agent"
            and row["state"] == "failure"
            and row.get("finished_at") is not None
            and isinstance(error, dict)
            and error.get("type") == "ModelOutputToolError"
            and error.get("category") == "model_output_tool_rejection"
            and error.get("stage") == "namespace"
            and isinstance(proof, dict)
            and proof.get("code") == error.get("code")
            and proof.get("code") in {"undeclared_function", "unexpected_namespace"}
            and type(proof.get("event_index")) is int
            and proof["event_index"] >= 0
            and all(
                isinstance(proof.get(key), str)
                and len(proof[key]) == 64
                and all(char in "0123456789abcdef" for char in proof[key])
                for key in ("provider_output_sha256", "mapping_sha256")
            )
        ):
            model_output_rejections.append(row)
            continue
        if (
            row["state"] in {"error", "failure"}
            and row.get("finished_at") is not None
            and isinstance(error, dict)
            and error.get("status_code") in {400, 413, 422}
        ):
            # A provider-side validation rejection is a definite response to
            # this exact request. It has no uncertain delivery to recover, and
            # malformed tool experiments must not be reported as an outage.
            rejected.append(row)
            continue
        if (
            agent_timed_out
            and row["principal"] == "agent"
            and row["state"] in {"error", "failure"}
            # Only a definite upstream HTTP error/rate-limit response is settled
            # by the budget ending; a transport failure has unknown delivery and
            # still requires proof of recovery.
            and isinstance(error, dict)
            and isinstance(error.get("status_code"), int)
            and (error["status_code"] >= 500 or error["status_code"] == 429)
            and not any(
                later["principal"] == "agent"
                and later["request_sha256"] == row["request_sha256"]
                and later["state"] == "success"
                and later["started_at"] >= row["started_at"]
                for later in rows[index + 1 :]
            )
        ):
            # The agent's budget (world deadline or real-time limit) ended the
            # Trial. An agent request that failed and was never answered can no
            # longer be retried within that budget; its delivery is settled by
            # the budget ending, not an unrecovered outage. It stays in the
            # audit; the Trial keeps its timeout outcome instead of being
            # reclassified as a model-service fault and rerun (R191: 3 Trials).
            row = {**row, "settled_by": "agent_budget_ended"}
            cancelled.append(row)
            continue
        # A client that timed out resends the identical request while the
        # abandoned one is still hanging upstream (R191: Claude Code resent
        # after ~300 s, the original returned 500 after 1090 s). The resend
        # starts before the original finishes but still delivers exactly
        # this input, so it recovers it. Rows are ordered by start time.
        retry = next(
            (
                later
                for later in rows[index + 1 :]
                if (
                    later["principal"] == row["principal"]
                    and later["request_sha256"] == row["request_sha256"]
                    and later["state"] == "success"
                    and later["started_at"] >= row["started_at"]
                )
            ),
            None,
        )
        if retry is not None:
            recovered.append(
                {
                    "failed": row,
                    "recovered_by_request_id": retry["request_id"],
                    "proof": "identical_request_delivered"
                    if retry["started_at"] >= (row["finished_at"] or row["started_at"])
                    else "identical_request_delivered_by_client_resend",
                }
            )
            continue
        # I-9: A transient 429 rate-limit or client-side upstream cancellation
        # whose harness subsequently moved forward and succeeded (for example
        # after adding a fresh timestamp/inbox event that changed request_sha256)
        # is a recovered interruption rather than an unrecovered outage.
        is_rate_limit = (
            row["state"] in {"error", "failure"}
            and isinstance(error, dict)
            and (
                error.get("status_code") == 429
                or error.get("category") == "vendor_rate_limit"
            )
        )
        is_upstream_client_cancel = (
            row["state"] == "cancelled"
            and isinstance(error, dict)
            and error.get("category") == "client_cancelled"
            and error.get("stage") in {None, "upstream"}
        )
        if is_rate_limit or is_upstream_client_cancel:
            min_ts = (
                (row["finished_at"] or row["started_at"])
                if is_rate_limit
                else row["started_at"]
            )
            subsequent = next(
                (
                    later
                    for later in rows[index + 1 :]
                    if (
                        later["principal"] == row["principal"]
                        and (
                            row.get("model") is None
                            or later.get("model") is None
                            or later.get("model") == row.get("model")
                        )
                        and later["state"] == "success"
                        and later["started_at"] >= min_ts
                    )
                ),
                None,
            )
            if subsequent is not None:
                recovered.append(
                    {
                        "failed": row,
                        "recovered_by_request_id": subsequent["request_id"],
                        "proof": (
                            "subsequent_principal_success_after_rate_limit"
                            if is_rate_limit
                            else "superseded_by_subsequent_success"
                        ),
                    }
                )
                continue
        unresolved.append(row)
    return {
        "unresolved": unresolved,
        "recovered": recovered,
        "rejected": rejected,
        "model_output_rejections": model_output_rejections,
        "deadline_cancellations": cancelled,
        "controller_cancellations": controller_cancelled,
        "controller_termination": controller_termination,
    }
