"""Associate standard LiteLLM dump artifacts with Harbor trials."""

from __future__ import annotations

import json
import math
from uuid import UUID
import hashlib
import gzip
import os
from datetime import datetime
from pathlib import Path

from harbor.models.trial.outcome import (
    ClassifiedTrialError,
    EvaluatorFaultError,
    EvidenceFaultError,
    ModelServiceFaultError,
)


def sync_gateway_usage(trial: str, output: Path) -> dict | None:
    root = os.environ.get("LIFEWORLD_MODEL_GATEWAY_STATE")
    if not root:
        return None
    from lifeworld.model_service.dump import usage_summary, write_json

    try:
        value = usage_summary(Path(root), trial)
        write_json(output, value)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise EvidenceFaultError(
            "Cannot read model usage evidence", code="model_usage_invalid"
        ) from error
    return value


def principal_service(
    service: dict[str, str], *, trial: str, role: str, interface: str
) -> dict[str, str]:
    from lifeworld.model_service.configuration import (
        ENDPOINT_PROTOCOLS,
        model_digest,
        model_token_limits,
        native_model_settings,
    )
    from lifeworld.model_service.dump import register_identity
    from lifeworld.model_service.registry import registered_snapshot

    if role.startswith("actor:") and service["protocol"] != "anthropic":
        raise ValueError(
            "Actor native Claude harness requires the anthropic model protocol"
        )
    root = Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"])
    registered = registered_snapshot(root)
    models = registered["models"]
    model = next((row for row in models if row["model_name"] == service["model"]), None)
    if model is None or service["protocol"] not in {
        ENDPOINT_PROTOCOLS[path] for path in model["model_info"]["supported_endpoints"]
    }:
        raise ValueError(
            "model and client protocol have no declared LiteLLM configuration"
        )
    if service["base_url"].rstrip("/").removesuffix("/v1") != os.environ[
        "LIFEWORLD_MODEL_BASE_URL"
    ].rstrip("/").removesuffix("/v1"):
        raise ValueError("model service bypasses the configured LiteLLM service")
    checked = registered["availability"].get(service["model"], {})
    if checked.get("digest") != model_digest(model) or service[
        "protocol"
    ] not in checked.get("protocols", []):
        raise ModelServiceFaultError(
            "Selected model protocol has not passed its current preflight",
            code="model_protocol_unavailable",
        )
    limits = model_token_limits(model["model_info"])
    native_settings = (
        native_model_settings(model)
        if role.startswith("actor:")
        or limits is not None
        and "harness_capabilities" in model["model_info"]
        else None
    )
    token = register_identity(root, trial=trial, principal=role, model=service["model"])
    from lifeworld.model_service.configuration import visible_model_name

    return {
        **service,
        # v3.6 F-3: the name clients configure and the agent can see. The
        # gateway maps it back to ``service["model"]`` (the platform alias)
        # from the bound identity, so routing and evidence keep the alias.
        "visible_model": visible_model_name(model),
        **(
            {"native_model_settings": json.dumps(native_settings)}
            if native_settings is not None
            else {}
        ),
        **({"model_token_limits": json.dumps(limits)} if limits is not None else {}),
        **(
            {
                "model_capabilities": json.dumps(
                    model["model_info"]["harness_capabilities"]
                )
            }
            if "harness_capabilities" in model["model_info"]
            else {}
        ),
        "api_key": token,
        "auth_token": token,
        "pdf_input": "native"
        if (
            service["protocol"] == "anthropic"
            and model["model_info"].get("supports_pdf_input") is True
            and model.get("litellm_params", {})
            .get("model", "")
            .startswith("anthropic/")
            and checked.get("native_pdf") is True
        )
        else "local",
    }


def _controller_termination(trial: str, directory: Path):
    for name, reason in (
        ("health-termination.json", "runtime_health_failed"),
        ("controller-termination.json", "controller_cancelled"),
        ("native-session-termination.json", "agent_terminal"),
    ):
        path = directory / name
        if not path.is_file():
            continue
        termination = json.loads(path.read_text())
        if (
            termination.get("trial") != trial
            or termination.get("principal") != "agent"
            or termination.get("reason") != reason
            or type(termination.get("requested_at")) not in (int, float)
            or type(termination.get("controller_joined_at")) not in (int, float)
            or termination["controller_joined_at"] < termination["requested_at"]
        ):
            raise ValueError(
                "model cancellation lacks an owned controller termination receipt"
            )
        if reason == "agent_terminal":
            final = json.loads(
                (directory / "agent" / "agent-termination.json").read_text()
            )
            from harbor.trial.agent_final_message import load_agent_final_message

            message, _ = load_agent_final_message(
                directory / "agent" / "agent-final-message.jsonl"
            )
            if (
                termination.get("action") not in {"DONE", "FAIL"}
                or final.get("action") != termination["action"]
                or final.get("source") != "agent"
                or not message
                or not isinstance(termination.get("session_id"), str)
                or not termination["session_id"]
                or datetime.fromisoformat(final["recorded_at"]).timestamp()
                > termination["requested_at"]
            ):
                raise ValueError(
                    "native shutdown lacks its committed terminal delivery"
                )
        return termination
    return None


def _participant_terminations(trial: str, directory: Path) -> list[dict]:
    """Only joined, controller-owned Actor cancellation receipts discharge calls."""
    receipts = []
    for path in directory.glob("*/closed.json"):
        scope = json.loads((path.parent / "scope.json").read_text())
        closed = json.loads(path.read_text())
        requested, joined = (
            closed.get("cancellation_requested_at"),
            closed.get("closed_at"),
        )
        if closed.get("source") != "trial_controller":
            continue
        if (
            scope.get("trial") != trial
            or not str(scope.get("principal", "")).startswith("actor:")
            or type(requested) not in (int, float)
            or type(joined) not in (int, float)
            or joined < requested
        ):
            raise ValueError("invalid participant controller termination receipt")
        receipts.append(
            {
                **scope,
                "requested_at": requested,
                "controller_joined_at": joined,
            }
        )
    return receipts


def _judge_terminations(trial: str, path: Path) -> list[dict]:
    if not path.exists():
        return []
    if path.is_symlink():
        raise ValueError("Judge termination must be an owned regular file")
    receipts = json.loads(path.read_text())
    if not isinstance(receipts, list):
        raise ValueError("Judge terminations must be an array")
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise ValueError("invalid Judge controller termination receipt")
        try:
            nonce = str(UUID(receipt.get("controller_call_id", "")))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid Judge controller call identity") from None
        if (
            receipt.get("trial") != trial
            or receipt.get("principal") != "judge"
            or receipt.get("reason")
            not in {"judge_deadline", "judge_controller_cancelled"}
            or not isinstance(receipt.get("request_id"), str)
            or not isinstance(receipt.get("controller_call_id"), str)
            or receipt["controller_call_id"] != nonce
            or not isinstance(receipt.get("model"), str)
            or not receipt["model"]
            or type(receipt.get("requested_at")) not in (int, float)
            or type(receipt.get("controller_joined_at")) not in (int, float)
            or not math.isfinite(receipt["requested_at"])
            or not math.isfinite(receipt["controller_joined_at"])
            or receipt["controller_joined_at"] < receipt["requested_at"]
        ):
            raise ValueError("invalid Judge controller termination receipt")
    identities = [receipt["controller_call_id"] for receipt in receipts]
    if len(identities) != len(set(identities)):
        raise ValueError("duplicate Judge controller call identity")
    return receipts


def _append_judge_terminations(path, trial, model, cancellations, *, joined_at):
    from lifeworld.model_service.dump import write_json

    receipts = _judge_terminations(trial, path)
    receipts.extend(
        {
            **row,
            "trial": trial,
            "principal": "judge",
            "model": model,
            "controller_joined_at": joined_at,
        }
        for row in cancellations
    )
    write_json(path, receipts)


def collect_gateway_records(
    trial: str,
    output: Path,
    *,
    agent_timed_out: bool = False,
    judge_gateway_states: tuple[Path, ...] = (),
) -> None:
    from lifeworld.model_service.dump import iter_calls, write_json
    from lifeworld.model_service.registry import registry_provenance

    root = Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"])
    output.mkdir(parents=True, exist_ok=True)
    from .trajectory_export import CuaTrajectoryExporter
    from .model_evidence_records import write_record
    from .model_delivery import audit_delivery, delivery_receipt

    try:
        roots = [root.resolve(), *(path.resolve() for path in judge_gateway_states)]
        if len(set(roots)) != len(roots):
            raise ValueError("duplicate model evidence source identity")
        provenances = [registry_provenance(path) for path in roots]
        with CuaTrajectoryExporter(
            trial, output, output.parent / "sidecar", resumable=True
        ) as exporter:
            request_ids = []
            incomplete = []
            deliveries = []
            heads = {}
            verified_blobs = set()
            progress = output / ".export-progress"
            progress.mkdir(exist_ok=True)

            def digest(path):
                with path.open("rb") as stream:
                    return hashlib.file_digest(stream, "sha256").hexdigest()

            def skip_committed(request_id, head):
                heads[request_id] = list(head)
                receipt = progress / (request_id + ".json")
                if not receipt.exists():
                    return False
                saved = json.loads(receipt.read_text())
                if (
                    saved.get("trial") != trial
                    or saved.get("head") != list(head)
                    or saved.get("incomplete")
                ):
                    return False
                prepared = exporter.prepared / (request_id + ".json")
                original = output / (request_id + ".json")
                if not original.is_file() or not prepared.is_file():
                    # A killed writer may have committed a progress pointer
                    # before the filesystem retained all derived files. The
                    # immutable gateway source remains the replay authority.
                    return False
                if (
                    digest(original) != saved["record_sha256"]
                    or digest(prepared) != saved["prepared_sha256"]
                ):
                    raise ValueError(
                        "committed export progress differs from its evidence"
                    )
                # Content-addressed records own their blobs as well as the
                # small JSON pointer. Verify each unique raw blob once per
                # pass, without rebuilding every repeated prompt/event.
                for path in (original, prepared):
                    value = json.loads(path.read_text())
                    for reference in value.get("_evidence_blobs", []):
                        identity = reference["sha256"]
                        if len(identity) != 64 or any(
                            c not in "0123456789abcdef" for c in identity
                        ):
                            raise ValueError("invalid export blob identity")
                        blob = path.parent / "blobs" / (identity + ".gz")
                        if not blob.is_file():
                            return False
                        if blob not in verified_blobs:
                            data = gzip.decompress(blob.read_bytes())
                            if hashlib.sha256(data).hexdigest() != identity:
                                raise ValueError("cached export blob digest mismatch")
                            verified_blobs.add(blob)
                exporter.add_prepared(request_id, saved["started_at"])
                deliveries.append(saved["delivery"])
                request_ids.append(request_id)
                if saved["incomplete"]:
                    incomplete.append(request_id)
                return True

            def records():
                seen = set()
                for index, source in enumerate(roots):

                    def owned_skip(request_id, head):
                        if request_id in seen:
                            raise ValueError(
                                "duplicate model request across evidence roots"
                            )
                        seen.add(request_id)
                        skipped = skip_committed(request_id, head)
                        if skipped and index and deliveries[-1]["principal"] != "judge":
                            raise ValueError(
                                "Judge continuation root contains another principal"
                            )
                        return skipped

                    for record in iter_calls(source, trial, skip_committed=owned_skip):
                        if index and record["principal"] != "judge":
                            raise ValueError(
                                "Judge continuation root contains another principal"
                            )
                        yield record
                        del record

            for record in records():
                delivery = delivery_receipt(record)
                deliveries.append(delivery)
                request_ids.append(record["request_id"])
                # A failed call may have been rejected before reaching the provider.
                if record["state"] == "pending" or (
                    record["state"] == "success" and not record["provider_attempts"]
                ):
                    incomplete.append(record["request_id"])
                write_record(output / f"{record['request_id']}.json", record)
                exporter.add(record)
                request_id = record["request_id"]
                if request_id in heads:
                    write_json(
                        progress / (request_id + ".json"),
                        {
                            "trial": trial,
                            "head": heads[request_id],
                            "record_sha256": digest(output / (request_id + ".json")),
                            "prepared_sha256": digest(
                                exporter.prepared / (request_id + ".json")
                            ),
                            "started_at": record["started_at"],
                            "delivery": delivery,
                            "incomplete": request_id in incomplete,
                        },
                    )
                del record
            provenance = provenances[0]
            if judge_gateway_states:
                provenance = {
                    **provenance,
                    "judge_continuation_sources": [
                        {"gateway_state": str(path), "provenance": value}
                        for path, value in zip(roots[1:], provenances[1:], strict=True)
                    ],
                }
            from lifeworld.model_service.participants import export_participant_evidence

            export_participant_evidence(root, trial, output / "participant-sessions")
            write_json(output / "provenance.json", provenance)
            write_json(
                output / "manifest.json",
                {
                    "trial": trial,
                    "source": "litellm_dump",
                    "record_storage": "content_addressed",
                    "requests": len(request_ids),
                    "request_ids": request_ids,
                    "incomplete_request_ids": incomplete,
                },
            )
            if incomplete:
                raise EvidenceFaultError(
                    f"Unfinished or unassociated model dump: {incomplete}",
                    code="model_trace_incomplete",
                )
            exporter.finish()
            termination = _controller_termination(trial, output.parent)
            audit = audit_delivery(
                deliveries,
                agent_timed_out=agent_timed_out,
                controller_termination=termination,
                participant_terminations=_participant_terminations(
                    trial, output / "participant-sessions"
                ),
                judge_terminations=_judge_terminations(
                    trial, output.parent / "judge-terminations.json"
                ),
            )
            write_json(output / "delivery-audit.json", audit)
            if audit["unresolved"]:
                raise ModelServiceFaultError(
                    "Model delivery has no verified recovery: "
                    + json.dumps(audit["unresolved"]),
                    code="model_delivery_unrecovered",
                )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise EvidenceFaultError(
            f"Cannot collect model dump and CUA conversation evidence: {type(error).__name__}: {error}",
            code="model_trace_invalid",
        ) from error


def collect_model_evidence(
    trial: str,
    output: Path,
    *,
    agent_timed_out: bool = False,
    judge_gateway_states: tuple[Path, ...] = (),
) -> dict:
    """Return only small accounting/failure receipts across the process boundary."""
    failures = []
    usage = None
    usage_error = None

    def record(error: Exception) -> None:
        if not isinstance(error, ClassifiedTrialError):
            error = EvaluatorFaultError(
                str(error),
                code="model_trace_collection_failed",
                phase="model_inference",
            )
        failure = error.failure.model_dump(mode="json")
        failure["message"] = failure["message"][:8192]
        failures.append(failure)

    try:
        collect_gateway_records(
            trial,
            output,
            agent_timed_out=agent_timed_out,
            judge_gateway_states=judge_gateway_states,
        )
    except Exception as error:
        record(error)
    try:
        usage = sync_gateway_usage(trial, output.parent / "model-usage.json")
    except Exception as error:
        usage_error = str(error)[:8192]
        record(error)
    return {
        "trial": trial,
        "usage": usage,
        "usage_error": usage_error,
        "failures": failures,
    }


async def close_participant_services(services):
    import httpx

    async with httpx.AsyncClient(timeout=40) as client:
        for service in services:
            response = await client.delete(
                service["base_url"].rstrip("/").removesuffix("/v1")
                + "/participants/sessions",
                headers={
                    "Authorization": "Bearer "
                    + (service.get("auth_token") or service["api_key"])
                },
            )
            response.raise_for_status()
