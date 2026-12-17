"""Resume pending Judge scoring on a Trial's frozen evidence without re-running the Agent.

Invoked inside a lightweight controller container by ``scripts/rejudge_local_trial.sh``
with a freshly started local model gateway. All integrity checks from
:mod:`harbor.environments.lifeworld.judge_recovery` remain strictly enforced
(frozen evidence SHA-256, frozen rubric/input digest, and capacity-independent
Judge model route digest).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

from harbor.environments.lifeworld.judge_recovery import (
    CONTINUABLE_CODES,
    JOURNAL as JUDGE_JOURNAL,
    resume_scoring,
)
from harbor.lifeworld_support.trial_evidence import (
    JOURNAL as EVIDENCE_JOURNAL,
    SCORING_FAILURE_CODES,
)

_RESOLVED_FAILURE_CODES = frozenset({"judge_scoring_pending", *CONTINUABLE_CODES, *SCORING_FAILURE_CODES})


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def can_rejudge_attempt(attempt_dir: Path | None, *, include_complete: bool = True) -> bool:
    """True when an unarchived attempt directory has frozen Judge input ready for (re-)scoring."""
    if attempt_dir is None or not attempt_dir.is_dir():
        return False
    if (attempt_dir / "archive-manifest.json").exists():
        return False
    judge_input = _read_json(attempt_dir / "verifier" / "judge-input.json")
    if not isinstance(judge_input, dict):
        return False
    evidence_rel = judge_input.get("evidence")
    if isinstance(evidence_rel, str) and evidence_rel:
        evidence_path = attempt_dir / evidence_rel
        if evidence_path.is_symlink() or not evidence_path.is_file():
            return False
    journal = _read_json(attempt_dir / JUDGE_JOURNAL)
    if not isinstance(journal, dict):
        return False
    allowed = {"pending", "running", "complete"} if include_complete else {"pending", "running"}
    return journal.get("status") in allowed


def _reset_complete_checkpoints(trial_dir: Path, journal: dict[str, Any]) -> None:
    """Reset a completed Judge journal and group checkpoints back to pending for full re-scoring.

    All frozen input / evidence SHA-256 / model scoring_digest invariants remain strictly
    enforced by :func:`resume_scoring`.
    """
    groups_dir = trial_dir / "verifier" / "judge-groups"
    if groups_dir.is_dir():
        for path in sorted(groups_dir.glob("*.json")):
            record = _read_json(path)
            if (
                isinstance(record, dict)
                and record.get("status") == "complete"
                and "group" in record
                and isinstance(record.get("input_digest"), str)
            ):
                _write_json_atomic(
                    path,
                    {
                        "group": record["group"],
                        "input_digest": record["input_digest"],
                        "status": "pending",
                    },
                )
    updated_journal = {
        "trial": journal["trial"],
        "input_digest": journal["input_digest"],
        "status": "pending",
    }
    _write_json_atomic(trial_dir / JUDGE_JOURNAL, updated_journal)


def _derive_final_status(remaining_failures: list[dict[str, Any]], verifier_status: str | None) -> str:
    """Preserve real agent/world failures while clearing resolved judge-pending faults."""
    for fault in ("WORLD_ENGINE_FAULTED", "EVALUATOR_FAULTED", "MODEL_SERVICE_FAULTED", "EVIDENCE_FAULTED"):
        if any(str(item.get("status") or "") == fault for item in remaining_failures):
            return fault
    for terminal in ("AGENT_FAILED", "ABANDONED", "EXPIRED"):
        if any(str(item.get("status") or "") == terminal for item in remaining_failures):
            return terminal
    return str(verifier_status or "SCORED")


def publish_rejudge_result(trial_dir: Path, verifier: dict[str, Any]) -> dict[str, Any]:
    """Atomically publish completed re-judge scores back into the Trial directory."""
    scorecard = verifier.get("score_breakdown")
    if isinstance(scorecard, dict):
        _write_json_atomic(trial_dir / "score-breakdown.json", scorecard)

    result_path = trial_dir / "result.json"
    result = _read_json(result_path) or {}
    prior_failures = [
        item
        for item in (result.get("failures") or [])
        if isinstance(item, dict) and str(item.get("code") or "") not in _RESOLVED_FAILURE_CODES
    ]
    new_failures = [
        item for item in (verifier.get("failures") or []) if isinstance(item, dict)
    ]
    seen_keys = {(f.get("code"), f.get("message")) for f in prior_failures}
    merged_failures = list(prior_failures)
    for item in new_failures:
        key = (item.get("code"), item.get("message"))
        if key not in seen_keys:
            merged_failures.append(item)
            seen_keys.add(key)

    final_status = _derive_final_status(merged_failures, verifier.get("status"))
    verifier_result = result.get("verifier_result")
    if not isinstance(verifier_result, dict):
        verifier_result = {}
    if isinstance(verifier.get("rewards"), dict):
        rewards_copy = dict(verifier["rewards"])
        if rewards_copy.get("lifeworld_score") is None and rewards_copy.get("reward") is not None:
            rewards_copy["lifeworld_score"] = rewards_copy["reward"]
        verifier_result["rewards"] = rewards_copy
    elif verifier.get("rewards") is not None:
        verifier_result["rewards"] = verifier["rewards"]
    if isinstance(scorecard, dict):
        verifier_result["score_breakdown"] = scorecard
    verifier_result["status"] = final_status
    verifier_result["failures"] = merged_failures
    result["verifier_result"] = verifier_result
    result["failures"] = merged_failures
    result["status"] = final_status
    if final_status == "SCORED" and not merged_failures:
        result["exception_info"] = None
    if "model_evidence_pending" in result:
        result["model_evidence_pending"] = False
    _write_json_atomic(result_path, result)

    retry_journal_path = trial_dir / EVIDENCE_JOURNAL
    retry_journal = _read_json(retry_journal_path)
    if isinstance(retry_journal, dict):
        retry_journal["status"] = "complete"
        retry_journal["judge_pending"] = False
        _write_json_atomic(retry_journal_path, retry_journal)

    reward = None
    rewards = verifier.get("rewards")
    if isinstance(rewards, dict) and isinstance(rewards.get("reward"), (int, float)):
        reward = float(rewards["reward"])
    elif isinstance(scorecard, dict) and isinstance(scorecard.get("normalized_score"), (int, float)):
        reward = float(scorecard["normalized_score"])
    return {
        "status": final_status,
        "reward": reward,
        "failures": merged_failures,
    }


def rejudge_trial(
    trial_dir: Path,
    *,
    gateway_port: int,
    timeout: float = 1200.0,
) -> dict[str, Any]:
    trial_dir = Path(trial_dir).resolve()
    journal = _read_json(trial_dir / JUDGE_JOURNAL)
    if not isinstance(journal, dict) or not isinstance(journal.get("trial"), str):
        raise ValueError(f"Missing or invalid {JUDGE_JOURNAL} in {trial_dir}")
    if journal.get("status") == "complete":
        _reset_complete_checkpoints(trial_dir, journal)
    trial_name = journal["trial"]
    verifier = asyncio.run(
        resume_scoring(
            trial_dir,
            trial_name,
            timeout=timeout,
            base_url_override=f"http://127.0.0.1:{gateway_port}",
        )
    )
    return publish_rejudge_result(trial_dir, verifier)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial_dir", type=Path)
    parser.add_argument("--gateway-port", type=int, required=True)
    parser.add_argument("--timeout", type=float, default=1200.0)
    args = parser.parse_args(argv)
    summary = rejudge_trial(
        args.trial_dir,
        gateway_port=args.gateway_port,
        timeout=args.timeout,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
