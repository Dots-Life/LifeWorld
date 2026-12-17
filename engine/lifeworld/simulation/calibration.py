"""Deterministic, bounded calibration checks for world dynamics declarations and rollouts.

Declaration checks validate stability; the Xihe report additionally settles a
materialized world at bounded checkpoints and compares Agent-visible metrics to
release target bands. Long 30-day runs belong to the nightly tier.
"""

from __future__ import annotations

from math import sqrt
from typing import Any, Mapping


CALIBRATION_SCHEMA_ID = "lifeworld.dynamics-calibration"


def _rows(declaration: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = [dict(row) for row in declaration.get("macro_drivers", ())]
    rows.extend(dict(row) for row in declaration.get("background_processes", ()))
    return rows


def _traffic_metric(row: Mapping[str, Any]) -> tuple[dict[str, float], list[str]]:
    profile = row.get("hour_profile") or row.get("hour_factors") or {}
    if isinstance(profile, list):
        values = {str(i): float(value) for i, value in enumerate(profile)}
    else:
        values = {
            str(i): float(profile.get(str(i), profile.get(i, 1.0))) for i in range(24)
        }
    issues = []
    if any(value < 0 for value in values.values()):
        issues.append("traffic hour profile contains a negative factor")
    peak = max(values.values(), default=0.0)
    offpeak_hours = (0, 1, 2, 3, 4, 5, 22, 23)
    offpeak = sum(values[str(hour)] for hour in offpeak_hours) / len(offpeak_hours)
    if peak <= 0 or offpeak <= 0 or peak < offpeak * 1.25:
        issues.append("traffic profile has no defensible peak/off-peak separation")
    return {
        "peak_factor": peak,
        "offpeak_factor": offpeak,
        "peak_offpeak_ratio": peak / offpeak if offpeak else 0.0,
    }, issues


def calibrate_world_dynamics(
    declaration: Mapping[str, Any], *, horizon_hours: int = 72, seed: int = 0
) -> dict[str, Any]:
    """Return a deterministic report and fail only on explicit calibration issues.

    ``horizon_hours`` bounds the reported observation window (and is not a
    request to fast-forward the Engine). ``seed`` is included for reproducible
    report provenance; declaration-level metrics are seed-independent.
    """
    issues: list[str] = []
    if not isinstance(declaration, Mapping):
        return {
            "schema_id": CALIBRATION_SCHEMA_ID,
            "ok": False,
            "issues": ["dynamics declaration must be an object"],
            "metrics": {},
        }
    if horizon_hours <= 0 or horizon_hours > 24 * 30:
        issues.append("horizon_hours must be within 1..720")
    rows = _rows(declaration)
    metrics: dict[str, Any] = {
        "horizon_hours": int(horizon_hours),
        "seed": int(seed),
        "process_count": len(rows),
    }
    markets = [row for row in rows if row.get("kind") == "market_network"]
    market_metrics = []
    for row in markets:
        volatility = dict(row.get("volatility") or {})
        omega = float(volatility.get("omega", 0.0))
        alpha = float(volatility.get("alpha", 0.08))
        beta = float(volatility.get("beta", 0.88))
        stationary = 1.0 - alpha - beta
        if omega < 0 or alpha < 0 or beta < 0 or stationary <= 0:
            issues.append(
                f"{row.get('process_id', 'market')}: unstable price volatility"
            )
            unconditional = 0.0
        else:
            unconditional = omega / stationary
            if unconditional <= 0:
                issues.append(
                    f"{row.get('process_id', 'market')}: zero price volatility"
                )
        market_metrics.append(
            {
                "process_id": row.get("process_id", ""),
                "omega": omega,
                "alpha": alpha,
                "beta": beta,
                "unconditional_variance": unconditional,
                "unconditional_std": sqrt(unconditional) if unconditional > 0 else 0.0,
            }
        )
    metrics["price_volatility"] = market_metrics
    if not markets:
        issues.append("no market_network process for price-volatility calibration")

    traffic_rows = [row for row in rows if row.get("kind") == "traffic_flow"]
    traffic_rows += [row for row in rows if row.get("kind") == "traffic_assignment"]
    traffic_metrics = []
    for row in traffic_rows:
        metric, row_issues = _traffic_metric(row)
        metric["process_id"] = row.get("process_id", "")
        traffic_metrics.append(metric)
        issues.extend(
            f"{row.get('process_id', 'traffic')}: {issue}" for issue in row_issues
        )
    metrics["congestion"] = traffic_metrics
    if not traffic_rows:
        issues.append("no traffic process for congestion calibration")

    return {
        "schema_id": CALIBRATION_SCHEMA_ID,
        "ok": not issues,
        "issues": issues,
        "metrics": metrics,
    }
