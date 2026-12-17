"""Deterministic author acceptance scenarios against the real Engine runtime."""

from __future__ import annotations

from pathlib import Path
from copy import deepcopy
from collections import Counter

from ..server.service import ToolError
from .expressions import resolve
from .fixture import build_fixture, read_json, owned
from .schema import AuthoringError


def run_scenarios(path):
    path = Path(path).resolve()
    value = read_json(path)
    if (
        set(value) != {"schema_id", "fixture", "cases"}
        or value["schema_id"] != "lifeworld.author-scenarios"
    ):
        raise AuthoringError(
            "invalid_scenarios", str(path), "declare schema_id, fixture and cases"
        )
    if type(value["cases"]) is not list or not 1 <= len(value["cases"]) <= 256:
        raise AuthoringError("invalid_scenarios", str(path), "non-empty cases required")
    report = {
        "schema_id": "lifeworld.author-report",
        "source": str(path),
        "ok": True,
        "cases": [],
    }
    ids = set()
    for case in value["cases"]:
        if (
            type(case) is not dict
            or set(case) - {"id", "purpose", "steps", "expected_process_rejections"}
            or not {"id", "purpose", "steps"} <= set(case)
            or type(case["id"]) is not str
            or not case["id"]
            or case["id"] in ids
            or type(case["purpose"]) is not str
            or type(case["steps"]) is not list
            or not case["purpose"]
            or not case["steps"]
        ):
            raise AuthoringError(
                "invalid_case",
                str(path),
                "unique id, purpose and non-empty steps required",
            )
        ids.add(case["id"])
        expected_rejections = Counter()
        expected_rows = case.get("expected_process_rejections", [])
        if type(expected_rows) is not list:
            raise AuthoringError(
                "invalid_expected_rejections", case["id"], "array required"
            )
        for rejection in expected_rows:
            keys = ("organization_ref", "process_id", "rule_id", "error_code")
            if (
                type(rejection) is not dict
                or set(rejection) != set(keys) | {"count"}
                or any(type(rejection[k]) is not str or not rejection[k] for k in keys)
                or type(rejection["count"]) is not int
                or rejection["count"] < 1
            ):
                raise AuthoringError(
                    "invalid_expected_rejection",
                    case["id"],
                    "declare organization_ref, process_id, rule_id, error_code and a positive count",
                )
            key = tuple(rejection[k] for k in keys)
            if key in expected_rejections:
                raise AuthoringError(
                    "duplicate_expected_rejection", case["id"], str(key)
                )
            expected_rejections[key] = rejection["count"]
        world, service = build_fixture(owned(path.parent, value["fixture"]))
        context = {"results": {}, "clock": {"seconds": world.clock.seconds()}}
        outcome = {
            "id": case["id"],
            "purpose": case["purpose"],
            "ok": True,
            "steps": [],
        }
        has_assertion = False
        for index, step in enumerate(case["steps"]):
            evidence = {"index": index, "kind": step.get("kind"), "ok": True}
            try:
                kind = step["kind"]
                if kind == "call":
                    if (
                        set(step)
                        != {"kind", "id", "operation", "arguments", "request_id"}
                        or step["id"] in context["results"]
                    ):
                        raise ValueError(
                            "call requires unique id, operation, arguments and request_id"
                        )
                    arguments = resolve(step["arguments"], context)
                    try:
                        result = service.call_tool(
                            step["operation"],
                            arguments,
                            request_id=step["request_id"],
                            source="author-scenario",
                        )
                    except ToolError as exc:
                        result = {
                            "error": str(exc),
                            "error_code": exc.code,
                            "author_diagnostic": str(exc.__cause__)
                            if exc.__cause__
                            else "",
                        }
                    context["results"][step["id"]] = result
                    evidence.update(
                        operation=step["operation"], result=deepcopy(result)
                    )
                elif kind == "process_report":
                    if set(step) != {"kind", "id"} or step["id"] in context["results"]:
                        raise ValueError("process_report requires a unique id")
                    context["results"][step["id"]] = world.get_system(
                        "organization_processes"
                    ).report()
                    evidence["result"] = deepcopy(context["results"][step["id"]])
                elif kind == "sleep":
                    if (
                        set(step) != {"kind", "seconds"}
                        or type(step["seconds"]) is not int
                        or not 0 < step["seconds"] <= 86400 * 365
                    ):
                        raise ValueError(
                            "sleep requires positive integer seconds within one year"
                        )
                    world.settle_until(world.clock.seconds() + step["seconds"])
                    context["clock"]["seconds"] = world.clock.seconds()
                    evidence["at_sec"] = world.clock.seconds()
                elif kind == "assert":
                    if (
                        set(step)
                        != {"kind", "actual", "operator", "expected", "because"}
                        or not step["because"]
                    ):
                        raise ValueError(
                            "assert requires actual, operator, expected and because"
                        )
                    has_assertion = True
                    actual, expected = (
                        resolve(step["actual"], context),
                        resolve(step["expected"], context),
                    )
                    op = step["operator"]
                    if op not in {
                        "equals",
                        "not_equals",
                        "contains",
                        "length_equals",
                        "greater_than",
                    }:
                        raise ValueError("unsupported assertion operator")
                    passed = {
                        "equals": lambda: (
                            type(actual) is type(expected) and actual == expected
                        ),
                        "not_equals": lambda: (
                            type(actual) is not type(expected) or actual != expected
                        ),
                        "contains": lambda: expected in actual,
                        "length_equals": lambda: len(actual) == expected,
                        "greater_than": lambda: actual > expected,
                    }[op]()
                    evidence.update(
                        actual=actual,
                        expected=expected,
                        because=step["because"],
                        ok=passed,
                    )
                    if not passed:
                        outcome["ok"] = False
                else:
                    raise ValueError("unsupported scenario step kind")
            except Exception as exc:
                evidence.update(ok=False, error=str(exc), error_type=type(exc).__name__)
                outcome["ok"] = False
            outcome["steps"].append(evidence)
            if not evidence["ok"]:
                break
        outcome["processes"] = world.get_system("organization_processes").report()
        outcome["uncovered_rules"] = [
            f"{process}/{rule}"
            for process, rules in outcome["processes"]["rule_coverage"].items()
            for rule, count in rules.items()
            if not count
        ]
        actual_rejections = Counter(
            tuple(
                row[k]
                for k in ("organization_ref", "process_id", "rule_id", "error_code")
            )
            for row in outcome["processes"]["rejections"]
        )
        outcome["process_rejections_accounted_for"] = (
            actual_rejections == expected_rejections
        )
        outcome["engine_fault"] = world.kernel.fault
        if (
            not has_assertion
            or outcome["engine_fault"]
            or not outcome["process_rejections_accounted_for"]
        ):
            outcome["ok"] = False
        report["ok"] = report["ok"] and outcome["ok"]
        report["cases"].append(outcome)
    return report
