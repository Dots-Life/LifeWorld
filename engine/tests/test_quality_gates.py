from dataclasses import replace

import pytest

from scripts.quality.app_coverage import (
    AppCoverageContract,
    CoverageProbe,
    run_app_coverage,
    validate_app_coverage_contracts,
)
from lifeworld.apps.manifests import (
    _public_domain_error,
    validate_manifests,
)
from scripts.world_data.calibration import world_background_calibration_report
from lifeworld.simulation.calibration import (
    calibrate_world_dynamics,
)


def test_coverage_runner_distinguishes_negative_empty_from_internal_error():
    contract = AppCoverageContract(
        "fake",
        (CoverageProbe("search"),),
        (CoverageProbe("search"),),
        (CoverageProbe("search", expected="ordinary_empty"),),
        (("search", "submit"),),
    )

    class Op:
        def __init__(self, name, kind):
            self.name, self.interaction_kind = name, kind

    class Interaction:
        operations = (Op("search", "query"), Op("submit", "command"))

    class P:
        interaction = Interaction()

    def runner(_app, probe):
        return (
            {"results": []}
            if probe.expected == "ordinary_empty"
            else {"results": [{"id": 1}]}
        )

    report = run_app_coverage(
        runner, contracts={"fake": contract}, packages={"fake": P()}
    )
    assert report["ok"]
    assert report["apps"]["fake"]["negative"]["ratio"] == 1.0
    failed = run_app_coverage(
        lambda *_: (_ for _ in ()).throw(RuntimeError("internal")),
        contracts={"fake": contract},
        packages={"fake": P()},
    )
    assert not failed["ok"]
    assert failed["apps"]["fake"]["negative"]["ratio"] == 0.0


def test_public_domains_reject_special_use_suffixes_and_keep_jitu_regression():
    assert _public_domain_error("jitu.cn") is None
    assert _public_domain_error("parcel.local")
    assert _public_domain_error("parcel.localhost")
    assert _public_domain_error("parcel.test")
    assert _public_domain_error("parcel.invalid")
    assert _public_domain_error("parcel.example")


def test_world_background_calibration_is_bounded_and_deterministic():
    first = world_background_calibration_report(horizon_hours=24)
    second = world_background_calibration_report(horizon_hours=24)
    assert first == second
    assert first["ok"], first["issues"]
    assert first["metrics"]["price_volatility"]
    assert "no task rollout" in first["scope"]
    assert "observed" not in first


def test_calibration_rejects_unbounded_or_flat_declarations():
    declaration = {
        "schema_id": "lifeworld.world-dynamics",
        "background_processes": [
            {
                "process_id": "m",
                "kind": "market_network",
                "volatility": {"omega": 0, "alpha": 0.5, "beta": 0.5},
            },
            {
                "process_id": "t",
                "kind": "traffic_flow",
                "edge_ids": ["e"],
                "hour_profile": [1] * 24,
            },
            {
                "process_id": "a",
                "kind": "appointment_pressure",
                "resource_ref": "r",
                "base_occupancy": 0.5,
                "slot_hour_profile": {"8": 1},
            },
        ],
    }
    report = calibrate_world_dynamics(declaration, horizon_hours=721)
    assert not report["ok"]
    assert any("horizon" in issue for issue in report["issues"])
    assert any("volatility" in issue for issue in report["issues"])
    assert any("peak/off-peak" in issue for issue in report["issues"])
