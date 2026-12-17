"""Attempt cohorts and bounded ledger statistics, independent of UI selection."""

from collections import Counter, defaultdict
from datetime import datetime
import math

from .cost import combine, valid_counter
from .evaluation_outcome import project_outcome


PHASES = (
    "queue",
    "initializing",
    "environment_setup",
    "agent_setup",
    "before_agent",
    "agent_execution",
    "terminal_observed",
    "post_agent_environment",
    "agent_artifacts",
    "verification",
    "artifact_collection",
    "before_cleanup_hook",
    "environment_cleanup",
    "model_evidence",
    "result_persistence",
    "end_hook",
)
FAULTS = {
    "WORLD_ENGINE_FAULTED",
    "EVALUATOR_FAULTED",
    "MODEL_SERVICE_FAULTED",
    "EVIDENCE_FAULTED",
}


def logical_key(row):
    task = (
        row.get("task_build_id")
        or row.get("build_id")
        or row.get("package_id")
        or row.get("case_id")
        or row.get("task_id")
    )
    return task, row.get("model_name"), row.get("agent_name")


def _order(row):
    # The catalog owns these timestamps. No file mtime is a run ordering key.
    stamp = datetime.fromisoformat(row["created_at"])
    if stamp.tzinfo is None:
        raise ValueError("Trial creation time must include a timezone")
    return stamp, row["id"]


def cohorts(rows, *, separate_experiments=False):
    unique = {row["id"]: row for row in rows}
    groups = defaultdict(list)
    unassigned = 0
    for row in unique.values():
        key = logical_key(row)
        if any(not isinstance(value, str) or not value for value in key):
            unassigned += 1
            continue
        if separate_experiments:
            key = (
                row.get("experiment_id") or row.get("retry_root_id") or row["id"],
                *key,
            )
        groups[key].append(row)
    first, latest, retries = [], [], []
    missing_first = retried = 0
    for attempts in groups.values():
        attempts.sort(key=_order)
        roots = [
            row
            for row in attempts
            if not row.get("retry_of")
            and row.get("retry_root_id") in {None, row["id"]}
            and (row.get("attempt_index") or 1) == 1
        ]
        initial = min(roots, key=_order) if roots else None
        if initial is None:
            missing_first += 1
        else:
            first.append(initial)
        latest.append(attempts[-1])
        later = [
            row for row in attempts if initial is None or row["id"] != initial["id"]
        ]
        retries.extend(later)
        retried += bool(later)
    return {
        "logical_combinations": len(groups),
        "distinct_task_builds": len(
            {
                logical_key(row)[0]
                for row in unique.values()
                if isinstance(logical_key(row)[0], str) and logical_key(row)[0]
            }
        ),
        "attempts": len(unique),
        "retry_attempts": len(retries),
        "retried_combinations": retried,
        "missing_first_attempts": missing_first,
        "unassigned_attempts": unassigned,
        "cohorts": {
            "first": first,
            "latest": latest,
            "retries": retries,
            "all": list(unique.values()),
        },
    }


def phase_durations(lifecycle, trial_id, created_at=None):
    """Sum closed host-time intervals per phase; never finish a live interval."""
    if (
        not isinstance(lifecycle, dict)
        or not isinstance(lifecycle.get("identity"), dict)
        or lifecycle["identity"].get("trial_name") != trial_id
    ):
        return {}
    events = lifecycle.get("events")
    if not isinstance(events, list):
        return {}
    parsed = []
    try:
        for event in events:
            if (
                not isinstance(event, dict)
                or not isinstance(event.get("phase"), str)
                or event["phase"] not in (*PHASES, "complete")
            ):
                return {}
            stamp = datetime.fromisoformat(event["occurred_at"])
            if stamp.tzinfo is None or (parsed and stamp < parsed[-1][1]):
                return {}
            parsed.append((event["phase"], stamp))
    except (ValueError, KeyError, TypeError):
        return {}
    measured = defaultdict(float)
    for (phase, start), (_, end) in zip(parsed, parsed[1:]):
        if phase in PHASES:
            measured[phase] += (end - start).total_seconds()
    # Earlier closed entries of the current phase are only a lower bound.
    if parsed and parsed[-1][0] != "complete":
        measured.pop(parsed[-1][0], None)
    if parsed and parsed[0][0] == "initializing" and isinstance(created_at, str):
        try:
            created = datetime.fromisoformat(created_at)
            if created.tzinfo is not None and created <= parsed[0][1]:
                measured["queue"] = (parsed[0][1] - created).total_seconds()
        except ValueError:
            pass
    return dict(measured)


def _business(row):
    status = row.get("trial_status")
    if (
        (status is not None and not isinstance(status, str))
        or status in FAULTS
        or row.get("model_evidence_pending")
    ):
        return "unknown"
    verifier = row.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
    score = rewards.get("lifeworld_score") if isinstance(rewards, dict) else None
    try:
        valid_score = (
            isinstance(score, (int, float))
            and not isinstance(score, bool)
            and math.isfinite(score)
            and 0 <= score <= 1
        )
    except OverflowError:
        valid_score = False
    if not valid_score:
        score = None
    outcome = project_outcome(row, {}, score, infrastructure_faults=FAULTS, warnings=[])
    if outcome["evaluation_valid"] is True:
        return "completed" if outcome["task_success"] else "unfinished"
    return "unknown"


def _cohort(rows, metrics):
    states, statuses, failures = Counter(), Counter(), Counter()
    business = Counter({"completed": 0, "unfinished": 0, "unknown": 0})
    values = defaultdict(list)
    known = complete = incomplete = missing = contributors = 0
    for row in rows:
        state, status = row.get("state"), row.get("trial_status")
        states[state if isinstance(state, str) and state else "unknown"] += 1
        statuses[status if isinstance(status, str) and status else "unknown"] += 1
        failures.update(
            {
                item["code"]
                for item in row.get("trial_failures") or []
                if isinstance(item, dict) and isinstance(item.get("code"), str)
            }
        )
        business[_business(row)] += 1
        metric = metrics[row["id"]]
        tokens = metric.get("token_accounting") or {}
        if not tokens.get("available"):
            missing += 1
        else:
            amount = tokens.get("known_total")
            if valid_counter(amount):
                known += amount
                contributors += 1
            if tokens.get("complete") is True:
                complete += 1
            else:
                incomplete += 1
        for phase, seconds in (metric.get("phase_durations") or {}).items():
            if (
                phase in PHASES
                and type(seconds) in {int, float}
                and math.isfinite(seconds)
                and seconds >= 0
            ):
                values[phase].append(seconds)
    known = known if contributors and valid_counter(known) else None
    measured = bool(rows) and complete == len(rows) and known is not None
    return {
        "attempts": len(rows),
        "states": dict(states),
        "execution_statuses": dict(statuses),
        "termination_codes": dict(failures),
        "business_outcomes": dict(business),
        "tokens": {
            "total": known if measured else None,
            "known_total": known if rows else None,
            "complete": measured,
            "complete_attempts": complete,
            "incomplete_attempts": incomplete,
            "missing_attempts": missing,
        },
        "model_cost": combine(metrics[row["id"]]["cost"] for row in rows),
        "phases": [
            {
                "phase": phase,
                "p95_seconds": sorted(values[phase])[
                    math.ceil(0.95 * len(values[phase])) - 1
                ]
                if values[phase]
                else None,
                "samples": len(values[phase]),
                "missing_attempts": len(rows) - len(values[phase]),
            }
            for phase in PHASES
        ],
    }


def summarize(rows, metrics, *, separate_experiments=False):
    result = cohorts(rows, separate_experiments=separate_experiments)
    result["cohorts"] = {
        name: _cohort(attempts, metrics) for name, attempts in result["cohorts"].items()
    }
    return result
