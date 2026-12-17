"""Coupled stochastic models for scientific macro and mesoscopic evolution.

The models are deliberately compact rather than econometrically universal. They
provide the properties LifeWorld needs: cross-series causality, persistent and
correlated shocks, volatility clustering, regime changes, hierarchical local
variation, deterministic replay, and an exact t=0 observation from offline data.
"""

from __future__ import annotations

import hashlib
import json
import math
from copy import deepcopy
from typing import Any

from ..kernel import CommandEnvelope
from .processes import (
    ProcessContext,
    ProcessDecision,
    ProcessDefinitionError,
    ProcessSpec,
    _macro_multiplier,
    _rng,
    register_process,
)


def _clip(value: float, lower: float, upper: float) -> float:
    return min(upper, max(lower, value))


def _canonical_digest(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _weighted_choice(stream, weights: dict[str, Any]) -> str:
    rows = [(str(key), max(0.0, float(value))) for key, value in weights.items()]
    total = sum(value for _, value in rows)
    if total <= 0:
        raise ProcessDefinitionError(
            "weighted choice requires positive probability mass"
        )
    point = stream.random() * total
    for key, weight in rows:
        point -= weight
        if point <= 0:
            return key
    return rows[-1][0]


def _factor_rows(config: dict[str, Any]) -> list[dict[str, Any]]:
    rows = config.get("factors") or []
    if not isinstance(rows, list) or not rows:
        raise ProcessDefinitionError("coupled_macro requires a non-empty factors list")
    result = []
    seen = set()
    for raw in rows:
        row = dict(raw)
        factor = str(row.get("factor", "")).strip()
        if not factor or factor in seen:
            raise ProcessDefinitionError("coupled_macro factors must have unique names")
        seen.add(factor)
        result.append(row)
    return result


def validate_scientific_spec(spec: ProcessSpec) -> None:
    """Reject unstable or internally inconsistent scientific declarations."""

    cfg = spec.config
    if spec.kind == "coupled_macro":
        rows = _factor_rows(cfg)
        factors = {str(row["factor"]) for row in rows}
        regimes_value = cfg.get("regimes")
        if not isinstance(regimes_value, dict) or not regimes_value:
            raise ProcessDefinitionError(
                f"{spec.process_id}: regimes must be a non-empty object"
            )
        regimes = dict(regimes_value)
        initial_regime = str(cfg.get("initial_regime", "")).strip()
        if initial_regime not in regimes:
            raise ProcessDefinitionError(
                f"{spec.process_id}: initial_regime is not declared"
            )
        transitions_value = cfg.get("transition_matrix")
        if not isinstance(transitions_value, dict) or set(transitions_value) != set(
            regimes
        ):
            raise ProcessDefinitionError(
                f"{spec.process_id}: transition_matrix must define every regime"
            )
        transitions = dict(transitions_value)
        for source, weights_value in transitions.items():
            if source not in regimes or not isinstance(weights_value, dict):
                raise ProcessDefinitionError(
                    f"{spec.process_id}: invalid transition row {source!r}"
                )
            weights = {str(key): float(value) for key, value in weights_value.items()}
            if set(weights) - set(regimes) or any(
                not math.isfinite(value) or value < 0 for value in weights.values()
            ):
                raise ProcessDefinitionError(
                    f"{spec.process_id}: transition rows must target declared regimes "
                    "with non-negative weights"
                )
            if sum(weights.values()) <= 0:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: transition row {source!r} has no mass"
                )
        for row in rows:
            factor = str(row["factor"])
            unknown_lags = set(row.get("cross_lag") or {}) - factors
            if unknown_lags:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {factor} references unknown cross-lag factors "
                    f"{sorted(unknown_lags)}"
                )
            persistence = float(row.get("persistence", 0.82))
            if not -0.995 <= persistence <= 0.995:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {factor} persistence must be within "
                    "[-0.995, 0.995]"
                )
            if float(row.get("long_run", row.get("initial", 1.0))) <= 0:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {factor} long_run must be positive"
                )
            if sum(v * v for v in row.get("loadings", {}).values()) > 1:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {factor} loading power exceeds one"
                )
            lower, upper = row.get("min_value", 0.01), row.get("max_value", 100.0)
            initial = row.get("initial", row.get("long_run", 1.0))
            if not 0 < lower <= initial <= upper:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {factor} invalid initial/bounds"
                )
            if row.get("seasonality", {}).get("period_sec", 86400) <= 0:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: {factor} period must be positive"
                )
            _validate_volatility(spec.process_id, factor, row.get("volatility") or {})
        # ||A**k||_inf < 1 is a sufficient stability certificate. Testing powers
        # accepts signed/cross-coupled stable systems whose single-step row sums
        # exceed one, without adding a numerical-library dependency.
        names = [row["factor"] for row in rows]
        matrix = [
            [
                float(row.get("cross_lag", {}).get(name, 0))
                + (float(row.get("persistence", 0.82)) if name == row["factor"] else 0)
                for name in names
            ]
            for row in rows
        ]
        power = matrix
        for _ in range(64):
            if max(sum(abs(v) for v in row) for row in power) < 1:
                break
            power = [
                [sum(a * b for a, b in zip(row, column)) for column in zip(*matrix)]
                for row in power
            ]
        else:
            raise ProcessDefinitionError(
                f"{spec.process_id}: cross-lag matrix has no contraction certificate within 64 steps"
            )
    elif spec.kind == "market_network":
        persistence = float(cfg.get("persistence", 0.86))
        mean_reversion = float(cfg.get("mean_reversion", 0.10))
        if not 0 <= persistence < 1 or not 0 <= mean_reversion <= 1:
            raise ProcessDefinitionError(
                f"{spec.process_id}: market persistence/mean_reversion are out of range"
            )
        coefficient = persistence * (1 - mean_reversion)
        if abs(coefficient + cfg.get("price_feedback", -0.08)) >= 1:
            raise ProcessDefinitionError(f"{spec.process_id}: unstable market feedback")
        _validate_volatility(
            spec.process_id,
            "market_network",
            cfg.get("volatility") or {},
            beta_default=0.86,
        )


def _validate_volatility(
    process_id: str, label: str, value: dict[str, Any], *, beta_default=0.88
) -> None:
    omega = float(value.get("omega", 0.0))
    alpha = float(value.get("alpha", 0.08))
    beta = float(value.get("beta", beta_default))
    if (
        not all(math.isfinite(v) for v in (omega, alpha, beta))
        or omega < 0
        or alpha < 0
        or beta < 0
        or alpha + beta >= 1
    ):
        raise ProcessDefinitionError(
            f"{process_id}: {label} volatility requires omega >= 0, "
            "alpha/beta >= 0 and alpha + beta < 1"
        )


def initial_state_for(
    spec: ProcessSpec,
    view: dict[str, Any],
    macro: dict[str, float],
    at_sec: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a degenerate t=0 distribution from authoritative offline records."""

    cfg = spec.config
    source: Any = view
    state: dict[str, Any] = {}
    refs: list[str] = []

    if spec.kind == "coupled_macro":
        values = {}
        variance = {}
        for row in _factor_rows(cfg):
            factor = str(row["factor"])
            value = float(
                macro.get(factor, row.get("initial", row.get("long_run", 1.0)))
            )
            values[factor] = value
            variance[factor] = max(
                1e-12,
                float((row.get("volatility") or {}).get("initial_variance", 0.0001)),
            )
            refs.append(f"macro:{factor}")
        state = {
            "regime": str(cfg.get("initial_regime", "normal")),
            "values": values,
            "variance": variance,
            "innovations": {factor: 0.0 for factor in values},
        }
        source = values
    elif spec.kind == "market_network":
        cells = {}
        for area, categories in sorted((view.get("market_cells") or {}).items()):
            for category, raw in sorted(categories.items()):
                cell = dict(raw)
                key = f"{area}|{category}"
                demand = max(0.0, float(cell.get("demand", 1.0)))
                supply = max(1e-6, float(cell.get("supply", 1.0)))
                cells[key] = {
                    "area": str(area),
                    "category": str(category),
                    "demand": demand,
                    "supply": supply,
                    "initial_demand": demand,
                    "initial_supply": supply,
                    "demand_variance": float(cfg.get("initial_variance", 0.0004)),
                    "supply_variance": float(cfg.get("initial_variance", 0.0004)),
                    "demand_innovation": 0.0,
                    "supply_innovation": 0.0,
                }
                refs.append(f"market:{area}:{category}")
        state = {"cells": cells}
        source = view.get("market_cells") or {}
    elif spec.kind == "market_pricing":
        cell = dict(view.get("market") or {})
        state = {
            "ema_demand": float(cell.get("demand", cfg.get("base_demand", 1.0))),
            "ema_supply": float(cell.get("supply", cfg.get("base_supply", 1.0))),
        }
        refs.append(f"market:{cfg.get('area', '')}:{cfg.get('category', '')}")
        source = cell
    elif spec.kind == "macro_signal":
        factor = str(cfg.get("factor", cfg.get("factor_id", "")))
        value = float(macro.get(factor, cfg.get("initial", cfg.get("baseline", 1.0))))
        state = {
            "last_value": value,
            "variance": max(0.0, float(cfg.get("noise_std", 0.0))) ** 2,
            "innovation": 0.0,
        }
        refs.append(f"macro:{factor}")
        source = {factor: value}
    elif spec.kind == "traffic_flow":
        edges = view.get("edges") or {}
        state = {
            "edge_loads": {
                edge_id: float((edge or {}).get("load", 0.0))
                for edge_id, edge in edges.items()
            },
            "log_flow_gap": 0.0,
            "variance": float(
                cfg.get("initial_variance", float(cfg["noise_std"]) ** 2)
            ),
        }
        refs.extend(f"network-edge:{edge_id}" for edge_id in sorted(edges))
    elif spec.kind == "institution_workload":
        service = dict(view.get("service") or {})
        state = {
            "queue": max(
                0,
                int(
                    service.get(
                        "background_queue",
                        service.get("queue", service.get("waiting", 0)),
                    )
                ),
            ),
            "arrival_log_intensity": math.log(
                max(1e-9, float(cfg.get("arrival_rate_per_hour", 0.0)))
            ),
        }
        refs.append(
            "institution:"
            + str(
                cfg.get("institution_ref", cfg.get("institution_id", ""))
            ).removeprefix("institution:")
        )
        source = service
    elif spec.kind in {"aggregate_demand", "supply_arrival"}:
        inventory = dict(view.get("inventory") or {})
        state = {
            "initial_quantity": int(
                inventory.get("available", inventory.get("total", 0))
            ),
            "cumulative_quantity": 0,
            "log_intensity_gap": 0.0,
        }
        refs.append(str(cfg.get("target_ref", "")))
        source = inventory

    receipt = {
        "mode": "world_state_delta",
        "distribution": "delta",
        "at_sec": int(at_sec),
        "target_refs": sorted(ref for ref in refs if ref),
        "source_digest": _canonical_digest(source),
        "state_digest": _canonical_digest(state),
    }
    return state, receipt


@register_process("coupled_macro")
def coupled_macro(ctx: ProcessContext) -> ProcessDecision:
    """Regime-switching VAR(1) with factor-correlated GARCH innovations."""

    cfg = ctx.spec.config
    rows = _factor_rows(cfg)
    stream = _rng(ctx)
    regimes = dict(cfg["regimes"])
    previous_regime = str(ctx.state["regime"])
    transitions = dict(cfg["transition_matrix"])
    regime = _weighted_choice(stream, dict(transitions[previous_regime]))
    if regime not in regimes:
        raise ProcessDefinitionError(
            f"{ctx.spec.process_id}: transition selected undeclared regime {regime!r}"
        )
    regime_cfg = dict(regimes.get(regime) or {})
    previous = dict(ctx.state.get("values") or {})
    previous_variance = dict(ctx.state.get("variance") or {})
    previous_innovation = dict(ctx.state.get("innovations") or {})
    shared_names = sorted(
        {str(name) for row in rows for name in (row.get("loadings") or {})}
    )
    shared = {name: stream.gauss(0.0, 1.0) for name in shared_names}
    values: dict[str, float] = {}
    variances: dict[str, float] = {}
    innovations: dict[str, float] = {}
    commands = []

    gaps = {}
    for row in rows:
        factor = str(row["factor"])
        long_run = max(1e-9, float(row.get("long_run", row.get("initial", 1.0))))
        prior = max(1e-9, float(previous.get(factor, row.get("initial", long_run))))
        gaps[factor] = math.log(prior / long_run)

    for row in rows:
        factor = str(row["factor"])
        long_run = max(1e-9, float(row.get("long_run", row.get("initial", 1.0))))
        volatility = dict(row.get("volatility") or {})
        omega = max(0.0, float(volatility.get("omega", 0.000002)))
        alpha = float(volatility.get("alpha", 0.08))
        beta = float(volatility.get("beta", 0.88))
        prior_var = max(1e-12, float(previous_variance.get(factor, 0.0001)))
        prior_eps = float(previous_innovation.get(factor, 0.0))
        variance = omega + alpha * prior_eps * prior_eps + beta * prior_var
        variances[factor] = variance

        loadings = dict(row.get("loadings") or {})
        systematic = sum(
            float(weight) * shared.get(str(name), 0.0)
            for name, weight in loadings.items()
        )
        loading_power = sum(float(weight) ** 2 for weight in loadings.values())
        idiosyncratic_scale = math.sqrt(max(0.0, 1.0 - loading_power))
        standardized = systematic + idiosyncratic_scale * stream.gauss(0.0, 1.0)
        innovation = math.sqrt(variance) * standardized
        innovations[factor] = innovation

        gap = float(row.get("persistence", 0.82)) * gaps[factor]
        gap += sum(
            float(weight) * gaps.get(str(other), 0.0)
            for other, weight in (row.get("cross_lag") or {}).items()
        )
        regime_shift = dict(regime_cfg.get("factor_log_shifts") or {}).get(factor, 0.0)
        gap += float(regime_shift)
        seasonal = dict(row.get("seasonality") or {})
        if seasonal:
            period = max(1, int(seasonal.get("period_sec", 86400)))
            gap += float(seasonal.get("amplitude", 0.0)) * math.sin(
                2 * math.pi * ctx.now_sec / period + float(seasonal.get("phase", 0.0))
            )
        # Apply the declared domain bound in log space, before exp can overflow.
        value = math.exp(
            _clip(
                math.log(long_run) + gap + innovation,
                math.log(float(row.get("min_value", 0.01))),
                math.log(float(row.get("max_value", 100.0))),
            )
        )
        value = round(value, int(row.get("precision", 6)))
        values[factor] = value
        commands.append(
            CommandEnvelope(
                "simulation.macro.set",
                {"factor": factor, "value": value, "process_id": ctx.spec.process_id},
                source="system:simulation",
                aggregate_ref=f"macro:{factor}",
            )
        )

    return ProcessDecision(
        tuple(commands),
        {
            "regime": regime,
            "values": values,
            "variance": variances,
            "innovations": innovations,
        },
        {
            "previous_regime": previous_regime,
            "regime": regime,
            "shared_innovations": shared,
            "values": values,
            "conditional_variance": variances,
        },
    )


@register_process("market_network")
def market_network(ctx: ProcessContext) -> ProcessDecision:
    """Hierarchical network process over all market cells in one coupled model."""

    cfg = ctx.spec.config
    stream = _rng(ctx)
    cells = deepcopy((ctx.state.get("cells") or {}))
    if not cells:
        cells, _ = initial_state_for(ctx.spec, ctx.view, ctx.macro, ctx.now_sec)
        cells = cells["cells"]
    # Demand/supply are authoritative world state, not process-owned shadow
    # state.  Volatility and innovations remain private to this process.
    observed = {
        f"{area}|{category}": dict(value)
        for area, categories in (ctx.view.get("market_cells") or {}).items()
        for category, value in categories.items()
    }
    for key, row in cells.items():
        current = observed.get(key)
        if current is not None:
            row["demand"] = float(
                current.get(
                    "background_demand", current.get("demand", row.get("demand", 0.0))
                )
            )
            row["supply"] = float(
                current.get(
                    "background_supply", current.get("supply", row.get("supply", 1.0))
                )
            )
    areas = sorted({row["area"] for row in cells.values()})
    categories = sorted({row["category"] for row in cells.values()})
    global_demand = stream.gauss(0.0, 1.0)
    global_supply = stream.gauss(0.0, 1.0)
    area_shocks = {area: stream.gauss(0.0, 1.0) for area in areas}
    category_shocks = {category: stream.gauss(0.0, 1.0) for category in categories}
    persistence = float(cfg.get("persistence", 0.86))
    mean_reversion = float(cfg.get("mean_reversion", 0.10))
    price_feedback = float(cfg.get("price_feedback", -0.08))
    vol_cfg = dict(cfg.get("volatility") or {})
    omega = max(0.0, float(vol_cfg.get("omega", 0.000003)))
    alpha = float(vol_cfg.get("alpha", 0.08))
    beta = float(vol_cfg.get("beta", 0.86))
    demand_sigma = float(cfg.get("demand_shock_scale", 0.035))
    supply_sigma = float(cfg.get("supply_shock_scale", 0.025))
    commands = []
    next_cells = {}
    ratios = []

    for key in sorted(cells):
        row = dict(cells[key])
        area = str(row["area"])
        category = str(row["category"])
        demand = max(1e-9, float(row["demand"]))
        supply = max(1e-9, float(row["supply"]))
        initial_demand = max(1e-9, float(row["initial_demand"]))
        initial_supply = max(1e-9, float(row["initial_supply"]))
        demand_var = omega + alpha * float(row.get("demand_innovation", 0.0)) ** 2
        demand_var += beta * float(row.get("demand_variance", 0.0004))
        supply_var = omega + alpha * float(row.get("supply_innovation", 0.0)) ** 2
        supply_var += beta * float(row.get("supply_variance", 0.0004))

        demand_z = (
            0.52 * global_demand
            + 0.30 * area_shocks[area]
            + 0.25 * category_shocks[category]
            + 0.45 * stream.gauss(0.0, 1.0)
        )
        supply_z = (
            0.45 * global_supply
            + 0.35 * area_shocks[area]
            + 0.20 * category_shocks[category]
            + 0.50 * stream.gauss(0.0, 1.0)
        )
        # GARCH state stays in reference-variance units. Output scales do not
        # feed back into the variance recurrence a second time. Normalize the
        # hierarchical Gaussian mixture to unit variance.
        demand_innovation = (
            math.sqrt(demand_var)
            * demand_z
            / math.sqrt(0.52**2 + 0.30**2 + 0.25**2 + 0.45**2)
        )
        supply_innovation = (
            math.sqrt(supply_var)
            * supply_z
            / math.sqrt(0.45**2 + 0.35**2 + 0.20**2 + 0.50**2)
        )
        demand_eps = demand_sigma * demand_innovation / 0.02
        supply_eps = supply_sigma * supply_innovation / 0.02
        imbalance = math.log(demand / supply)
        demand_gap = math.log(demand / initial_demand)
        supply_gap = math.log(supply / initial_supply)
        macro_demand = math.log(max(1e-9, _macro_multiplier(ctx, cfg)))
        cost = (
            math.log(float(ctx.macro["cost_index"]))
            if cfg.get("cost_elasticity", 0.18) != 0
            else 0.0
        )

        gap_coefficient = persistence * (1.0 - mean_reversion)
        equilibrium_weight = 1.0 - gap_coefficient
        next_demand_gap = (
            gap_coefficient * demand_gap
            + price_feedback * imbalance
            + equilibrium_weight * macro_demand
            + demand_eps
        )
        next_supply_gap = (
            gap_coefficient * supply_gap
            - equilibrium_weight * float(cfg.get("cost_elasticity", 0.18)) * cost
            + supply_eps
        )
        next_demand = max(0.0, initial_demand * math.exp(next_demand_gap))
        next_supply = max(1e-6, initial_supply * math.exp(next_supply_gap))
        ratios.append(next_demand / next_supply)
        next_cells[key] = {
            **row,
            "demand": next_demand,
            "supply": next_supply,
            "demand_variance": demand_var,
            "supply_variance": supply_var,
            "demand_innovation": demand_innovation,
            "supply_innovation": supply_innovation,
        }

    frame = {
        key: {
            "area": row["area"],
            "category": row["category"],
            "demand": next_cells[key]["demand"],
            "supply": next_cells[key]["supply"],
        }
        for key, row in sorted(next_cells.items())
    }
    commands = [
        CommandEnvelope(
            "market.frame.commit",
            {
                "cells": frame,
                "bucket_sec": ctx.now_sec,
                "cause": f"process:{ctx.spec.process_id}",
            },
            source="system:simulation",
            aggregate_ref="market:city",
        )
    ]

    summary = {
        "cell_count": len(next_cells),
        "global_demand_shock": global_demand,
        "global_supply_shock": global_supply,
        "mean_demand_supply_ratio": sum(ratios) / len(ratios) if ratios else 1.0,
        "area_shocks": area_shocks,
        "category_shocks": category_shocks,
    }
    return ProcessDecision(tuple(commands), {"cells": next_cells}, summary)
