"""Author-side coverage, never made visible to a task's agent or participants."""

from copy import deepcopy
from pathlib import Path
import json


def _truth_refs(value):
    refs = set()
    if isinstance(value, dict):
        if isinstance(value.get("truth"), str):
            refs.add(value["truth"])
        for child in value.values():
            refs.update(_truth_refs(child))
    elif isinstance(value, list):
        for child in value:
            refs.update(_truth_refs(child))
    return refs


def evaluation_coverage(task, evaluation, bindings=None):
    """Report declared links, including gaps; never guess links from prose."""
    bindings = bindings or {}
    checks = {}
    truths = {row["id"]: row for row in evaluation["truths"]}
    for component in evaluation["components"]:
        for item in component["items"]:
            key = component["id"] + "." + item["id"]
            refs = _truth_refs(item) | set(item.get("evidence_truths", []))
            # References may be derived truths; retain their transitive sources.
            pending = list(refs)
            while pending:
                for ref in _truth_refs(truths.get(pending.pop(), {})) - refs:
                    refs.add(ref)
                    pending.append(ref)
            checks[key] = {
                "method": item["method"],
                "description": item.get("description", ""),
                "evidence": {
                    ref: deepcopy(truths[ref]) for ref in sorted(refs) if ref in truths
                },
            }
    requirements = []
    for row in task.get("requirements", {}).get("items", []):
        declared = bindings.get(row["id"], [])
        unknown = sorted(set(declared) - set(checks))
        if unknown:
            raise ValueError(f"requirement {row['id']} names unknown checks: {unknown}")
        requirements.append(
            {
                "id": row["id"],
                "statement": row["statement"],
                "evidence": row["evidence"],
                "checks": list(declared),
                "content_checks": deepcopy(row["checks"]),
                "coverage": "declared" if declared else "unmapped",
            }
        )
    return {
        "requirements": requirements,
        "checks": checks,
        "success_criteria": deepcopy(evaluation["aggregation"]),
        "unmapped_requirements": [
            row["id"] for row in requirements if not row["checks"]
        ],
        "scope": "Declared coverage only; this is not evidence of semantic correctness.",
    }


def task_report(root):
    from lifeworld.task_package.preflight import check_task

    root = Path(root).resolve()
    preflight = check_task(root)
    if preflight["issues"]:
        raise ValueError(json.dumps(preflight["issues"], ensure_ascii=False))
    task = json.loads((root / "task.json").read_text())
    report = {
        "task_id": task["task_id"],
        "release_id": task["release_id"],
        "native_software": task["desktop"].get("native_software", []),
        "software": task["software"],
        "persona": task["persona"],
        "runtime": task["agent_runtime"],
        "preflight": preflight,
    }
    if task["verifier"] == {"mode": "none"}:
        report.update(evaluation_mode="none", coverage=None)
        return report
    path = (root / task["verifier"]["evaluation"]).resolve()
    if not path.is_relative_to(root):
        raise ValueError("evaluation must be owned by the Task")
    evaluation = json.loads(path.read_text())
    bindings = {}
    coverage_path = root / "coverage.json"
    if coverage_path.exists():
        from lifeworld.task_package.requirements import digest

        coverage = json.loads(coverage_path.read_text())
        if set(coverage) != {"evaluation_sha256", "requirements"} or coverage[
            "evaluation_sha256"
        ] != digest(evaluation):
            raise ValueError("coverage mapping is not bound to the current evaluation")
        bindings = coverage["requirements"]
        if not isinstance(bindings, dict) or set(bindings) != {
            row["id"] for row in task.get("requirements", {}).get("items", [])
        }:
            raise ValueError("coverage must explicitly map every requirement")
        if any(
            not isinstance(rows, list) or any(type(v) is not str for v in rows)
            for rows in bindings.values()
        ):
            raise ValueError(
                "coverage check references must be lists of component.item strings"
            )
    report.update(
        evaluation_mode="formal",
        coverage=evaluation_coverage(task, evaluation, bindings),
    )
    return report
