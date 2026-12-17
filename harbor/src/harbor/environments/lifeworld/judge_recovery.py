"""Resume only unfinished rubric groups of a frozen, unarchived Trial.

This is a read-only scoring continuation used by the existing evidence recovery
lane. It never creates an environment, replays business actions or changes an
already committed judgement.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path

from harbor.models.trial.outcome import EvidenceFaultError

JOURNAL = "judge-recovery.json"
# Scoring faults that leave rubric groups unfinished on frozen evidence. They
# are resumed by the evidence lane; none of them is a Judge verdict.
CONTINUABLE_CODES = frozenset(
    {
        "judge_deadline",
        "judge_api_error",
        "judge_output_limit",
        "judge_evidence_read_limit",
    }
)


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _read(path):
    from harbor.lifeworld_support.trial_evidence import read_identity_document as _archive_identity

    return _archive_identity(path, 128 * 1024 * 1024)


def _write(path, value):
    from lifeworld.model_service.dump import write_json

    write_json(path, value)


def _journal(source, trial):
    value = _read(source / JOURNAL)
    if not isinstance(value, dict) or value.get("trial") != trial:
        raise ValueError("Judge continuation belongs to another Trial")
    if (
        set(value) != {"trial", "input_digest", "status"}
        or not isinstance(value["input_digest"], str)
        or value["status"] not in {"running", "pending", "complete"}
    ):
        raise ValueError("Judge continuation journal is invalid")
    return value


# Gateway admission capacity changes neither the upstream route nor the
# Judge's output. A capacity edit must not orphan pending continuations.
CAPACITY_FIELDS = frozenset({"max_parallel_requests"})


def _scoring_model(model):
    return {
        **model,
        "litellm_params": {
            key: value
            for key, value in model.get("litellm_params", {}).items()
            if key not in CAPACITY_FIELDS
        },
    }


def _model_digest(service, *, scoring=False):
    """Full route digest, or with ``scoring`` the capacity-independent one."""
    from lifeworld.model_service.configuration import model_digest

    model = _registered_model(service)
    return model_digest(_scoring_model(model) if scoring else model)


def _registered_model(service):
    from lifeworld.model_service.registry import registered_snapshot

    configured = os.environ.get("LIFEWORLD_MODEL_GATEWAY_STATE")
    if not configured:
        from harbor.lifeworld_support.trial_evidence import (
            JudgeContinuationConfigurationError,
        )

        raise JudgeContinuationConfigurationError(
            "Judge scoring requires LIFEWORLD_MODEL_GATEWAY_STATE"
        )
    models = registered_snapshot(Path(configured))["models"]
    return next(row for row in models if row["model_name"] == service["model"])


def prepare_scoring(*, source, trial, task, evidence_path, instruction, service):
    """Bind frozen scoring inputs before the first request, without credentials."""
    source = Path(source)
    if (source / "archive-manifest.json").exists():
        raise ValueError("Judge continuation cannot modify an archived Trial")
    relative = evidence_path.resolve().relative_to(source.resolve())
    value = {
        "trial": trial,
        "task": task,
        "instruction": instruction,
        "evidence": str(relative),
        "evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
        "service": {
            key: value
            for key, value in service.items()
            if key not in {"api_key", "auth_token"}
        },
        "model_digest": _model_digest(service),
        "scoring_digest": _model_digest(service, scoring=True),
    }
    path = source / "verifier" / "judge-input.json"
    if path.exists():
        if _read(path) != value:
            raise EvidenceFaultError(
                "Frozen Judge input changed", code="judge_input_changed"
            )
    else:
        _write(path, value)
    journal = source / JOURNAL
    if not journal.exists():
        _write(
            journal,
            {"trial": trial, "input_digest": _digest(value), "status": "running"},
        )
    elif _journal(source, trial)["input_digest"] != _digest(value):
        raise EvidenceFaultError(
            "Frozen Judge journal input changed", code="judge_input_changed"
        )
    return value


def finish_scoring(source, scorecard):
    path = source / JOURNAL
    journal = _read(path)
    failures = (scorecard or {}).get("failures", [])
    journal["status"] = (
        "pending"
        if any(row["code"] in CONTINUABLE_CODES for row in failures)
        else "complete"
    )
    _write(path, journal)


def pending_scoring(source, trial):
    path = source / JOURNAL
    if not path.exists():
        return False
    journal = _journal(source, trial)
    return journal.get("status") in {"running", "pending"}


class CheckpointedJudge:
    def __init__(self, client, source, identity):
        self.client, self.source, self.identity = client, source, identity

    def judge(self, *, item, evidence):
        from .verifier import _judge_content, _validate_judge_response

        groups = []
        for start in range(0, len(item["rubric"]), 4):
            part = deepcopy(item)
            part["rubric"] = part["rubric"][start : start + 4]
            group = {
                "task": item["task_id"],
                "component": item["component"]["id"],
                "item": item["id"],
                "group": start // 4,
            }
            path = (
                self.source / "verifier" / "judge-groups" / (_digest(group) + ".json")
            )
            fingerprint = _digest(
                {"source": self.identity, "item": part, "evidence": evidence}
            )
            record = (
                _read(path)
                if path.exists()
                else {"group": group, "input_digest": fingerprint, "status": "pending"}
            )
            if (
                record.get("group") != group
                or record.get("input_digest") != fingerprint
            ):
                raise EvidenceFaultError(
                    "Judge group input changed after checkpoint",
                    code="judge_input_changed",
                )
            if record.get("status") not in {"pending", "complete"} or set(record) != (
                {"group", "input_digest", "status", "result"}
                if record["status"] == "complete"
                else {"group", "input_digest", "status"}
            ):
                raise EvidenceFaultError(
                    "Invalid Judge group checkpoint", code="judge_checkpoint_invalid"
                )
            if record.get("status") == "complete":
                result = record["result"]
                try:
                    _validate_judge_response(part, result)
                except ValueError as error:
                    raise EvidenceFaultError(
                        "Invalid completed Judge group", code="judge_checkpoint_invalid"
                    ) from error
            else:
                _write(path, record)
                result = self.client.judge(item=part, evidence=evidence)
                _validate_judge_response(part, result)
                _write(path, {**record, "status": "complete", "result": result})
            groups.append(result)
        if len(groups) == 1:
            return groups[0]
        result = {
            "criteria": [row for group in groups for row in group["criteria"]],
            "overall_reason": f"Evaluated {len(groups)} rubric groups; see criterion reasons and group audit.",
            "audit": {
                "provider": "agent-model-service",
                "protocol": self.client.protocol,
                "model": self.client.model,
                "rubric_groups": [group["audit"] for group in groups],
            },
        }
        _judge_content(item, result)
        return result


async def resume_scoring(
    source: Path,
    trial: str,
    *,
    timeout: float,
    base_url_override: str | None = None,
):
    from .judge_transport import OwnedJudgeTransport
    from .model_gateway import principal_service
    from .verifier import LifeWorldTaskVerifier, RuntimeJudgeClient
    from harbor.utils.evidence_executor import verifier_io
    from harbor.utils.verification import verification_budget, judge_deadline

    if (source / "archive-manifest.json").exists():
        raise ValueError("Judge continuation requires the mutable original Trial")
    value = _read(source / "verifier" / "judge-input.json")
    journal = _journal(source, trial)
    if (
        value.get("trial") != trial
        or journal.get("trial") != trial
        or journal.get("input_digest") != _digest(value)
    ):
        raise ValueError("Judge continuation input identity mismatch")
    # Inputs frozen before v3.6 I-16 carry only the full route digest.
    if (
        _model_digest(value["service"], scoring=True) != value["scoring_digest"]
        if "scoring_digest" in value
        else _model_digest(value["service"]) != value["model_digest"]
    ):
        raise ValueError("Judge model configuration changed since original scoring")
    evidence_path = source / value["evidence"]
    if (
        not evidence_path.resolve().is_relative_to(source.resolve())
        or evidence_path.is_symlink()
    ):
        raise ValueError("Judge evidence is outside the original Trial")
    raw = evidence_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != value["evidence_sha256"]:
        raise ValueError("Judge evidence differs from its frozen digest")
    service_input = dict(value["service"])
    if base_url_override:
        service_input["base_url"] = base_url_override
    service = principal_service(
        service_input, trial=trial, role="judge", interface="judge"
    )
    async with OwnedJudgeTransport(
        termination_path=source / "judge-terminations.json",
        trial=trial,
        model=service["model"],
    ) as transport:
        with verification_budget(timeout):

            def evaluate():
                client = RuntimeJudgeClient(
                    service,
                    read_response=transport.read_response,
                    deadline=judge_deadline(timeout),
                )
                return LifeWorldTaskVerifier(
                    task_id=value["task"]["task_id"],
                    evaluation=value["task"]["evaluation"]["evaluation"],
                    evidence=json.loads(raw),
                    agent_dir=source / "agent",
                    native_input_path=source / "agent/native-user-delivery.jsonl",
                    artifact_dir=source / "verifier/file-artifacts",
                    task_instruction=value["instruction"],
                    judge_concurrency=4,
                    judge=CheckpointedJudge(client, source, journal["input_digest"]),
                ).evaluate()

            rewards, scorecard = await verifier_io(evaluate, on_cancel=transport.cancel)
    finish_scoring(source, scorecard)
    if pending_scoring(source, trial):
        raise TimeoutError("Judge continuation exhausted this scoring attempt")
    # Publication belongs to the recovery owner after the complete model
    # delivery audit. A finished Judge alone cannot expose a training reward.
    return {
        "rewards": rewards,
        "score_breakdown": scorecard,
        "status": scorecard.get("status"),
        "failures": scorecard.get("failures", []),
    }
