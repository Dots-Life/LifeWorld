from __future__ import annotations

import json

from scripts import run_quality_gates


def test_release_report_contains_c07_task_and_product_gates(monkeypatch, capsys):
    monkeypatch.setattr(run_quality_gates, "validate_selected_manifests", lambda: [])
    monkeypatch.setattr(run_quality_gates, "validate_package_catalog", lambda: [])
    monkeypatch.setattr(
        run_quality_gates, "validate_current_world_packages", lambda _root: []
    )
    monkeypatch.setattr(
        run_quality_gates,
        "audit_task_instructions",
        lambda _root: {
            "schema_id": "lifeworld.task-authoring-quality",
            "ok": True,
            "task_count": 13,
            "issue_count": 0,
            "tasks": [],
        },
    )
    monkeypatch.setattr(
        run_quality_gates, "_current_product_packages", lambda: (object(),)
    )
    monkeypatch.setattr(
        run_quality_gates,
        "current_product_discoverability_issues",
        lambda _packages: (),
    )
    monkeypatch.setattr(
        run_quality_gates,
        "world_background_calibration_report",
        lambda *, horizon_hours: {"ok": True, "horizon_hours": horizon_hours},
    )

    assert run_quality_gates.main(["--tier", "fast", "--no-cache", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["ok"]
    assert report["task_authoring"]["task_count"] == 13
    assert report["task_authoring"]["issue_count"] == 0
    assert report["product_discoverability"] == {
        "ok": True,
        "app_count": 1,
        "issues": [],
    }
