"""Package execution incidents invalidate scoring, including recovered ones."""

import json
from typing import Any, cast

from harbor.models.trial.outcome import TrialFailure, TrialStatus


def component_execution_failures(evidence: object) -> list[TrialFailure]:
    invalid = TrialFailure(
        status=TrialStatus.EVIDENCE_FAULTED,
        code="component_failure_evidence_invalid",
        owner="evidence",
        phase="package_execution",
        message="Component failure evidence is absent or inconsistent",
    )
    if not isinstance(evidence, dict) or set(evidence) != {
        "failure_count",
        "active_count",
        "failures",
    }:
        return [invalid]
    data = cast(dict[str, Any], evidence)
    total, active, rows = (
        data[key] for key in ("failure_count", "active_count", "failures")
    )
    if (
        type(total) is not int
        or type(active) is not int
        or not 0 <= active <= total
        or type(rows) is not list
        or len(rows) != total
    ):
        return [invalid]
    seen = set()
    counted_active = 0
    for raw in rows:
        if type(raw) is not dict or set(raw) != {
            "kind",
            "instance_id",
            "incident_id",
            "code",
            "message",
            "world_time_sec",
            "recovered_at_sec",
        }:
            return [invalid]
        row = cast(dict[str, Any], raw)
        if (
            row["kind"] not in {"app", "service", "renderer"}
            or any(
                type(row[key]) is not str or not row[key]
                for key in ("instance_id", "incident_id", "code")
            )
            or type(row["message"]) is not str
        ):
            return [invalid]
        at, recovered = row["world_time_sec"], row["recovered_at_sec"]
        if (
            type(at) is not int
            or at < 0
            or (
                recovered is not None and (type(recovered) is not int or recovered < at)
            )
            or row["incident_id"] in seen
        ):
            return [invalid]
        seen.add(row["incident_id"])
        counted_active += recovered is None
    if counted_active != active:
        return [invalid]
    if total == 0:
        return []
    return [
        TrialFailure(
            status=TrialStatus.WORLD_ENGINE_FAULTED,
            code="package_execution_failed",
            owner="package_runtime",
            phase="package_execution",
            message=f"{total} package executions failed ({active} active): "
            + json.dumps(rows, ensure_ascii=False),
        )
    ]
