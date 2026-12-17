"""Published parameter and write-target contracts for background models."""

import math

COMMON = {"hour_profile", "weekday_profile", "macro_elasticities", "macro_sensitivity"}
PARAMETERS = {
    "macro_signal": {"hour_profile", "weekday_profile"}
    | set(
        "factor factor_id initial baseline amplitude period_sec phase persistence noise_std min_value max_value precision volatility".split()
    ),
    "coupled_macro": set("factors initial_regime regimes transition_matrix".split()),
    "aggregate_demand": COMMON
    | set(
        "target_ref market_ref base_rate_per_hour arrival_rate_per_hour price_elasticity intensity_persistence intensity_noise_std quantity_distribution".split()
    ),
    "supply_arrival": set(
        "target_ref quantity quantity_distribution disruption_probability recovery_probability reliability".split()
    ),
    "market_pricing": COMMON
    | set(
        "area category base_demand base_supply demand_noise_std ema_alpha supply_factor".split()
    ),
    "market_network": {"macro_elasticities", "macro_sensitivity"}
    | set(
        "persistence mean_reversion price_feedback cost_elasticity demand_shock_scale supply_shock_scale initial_variance volatility".split()
    ),
    "traffic_flow": COMMON
    | set(
        "base_flow base_flow_per_hour edge_ids network_edge_refs edge_weights flow_persistence initial_variance noise_std volatility".split()
    ),
    "traffic_assignment": set(
        "od_pairs include_base_demand background_capacity_share hour_factors route_choice_theta noise_std".split()
    ),
    "institution_workload": COMMON
    | set(
        "institution_ref institution_id service_id arrival_rate_per_hour service_rate_per_hour intensity_persistence intensity_noise_std".split()
    ),
    "risk_hazard": set(
        "rate_per_hour probability_per_interval incident_kind hazard_kind area severity affects detail recovery_after_sec".split()
    ),
    "information_publication": set(
        "source_ref topic payload area probability_per_interval valid_for_sec".split()
    ),
    "resource_flow": set(
        "target_ref quantity_distribution amount direction reason".split()
    ),
    "policy_transition": {"policy"},
    "network_diffusion": set(
        "layer_id origin_ref target_refs topic payload confidence repeat".split()
    ),
    "external_observation": {"event_type", "payload"},
}
UNIT_INTERVAL = set(
    "base_occupancy base_pressure pressure_persistence flow_persistence intensity_persistence recovery_probability disruption_probability reliability probability_per_interval confidence ema_alpha mean_reversion".split()
)
NONNEGATIVE = set(
    "noise_std intensity_noise_std demand_noise_std demand_shock_scale supply_shock_scale initial_variance base_rate_per_hour arrival_rate_per_hour service_rate_per_hour base_flow base_flow_per_hour rate_per_hour background_capacity_share valid_for_sec recovery_after_sec".split()
)
MAPS = set(
    "hour_profile weekday_profile slot_hour_profile slot_weekday_profile macro_elasticities macro_sensitivity edge_weights".split()
)


def validate_parameters(spec):
    from .processes import ProcessDefinitionError

    cfg = spec.config

    def finite_tree(value):
        if isinstance(value, dict):
            for item in value.values():
                finite_tree(item)
        elif isinstance(value, list):
            for item in value:
                finite_tree(item)
        elif type(value) in (int, float) and not math.isfinite(value):
            raise ProcessDefinitionError(
                f"{spec.process_id}: parameters must be finite"
            )

    finite_tree(cfg)
    if spec.kind == "traffic_flow" and "noise_std" not in cfg:
        raise ProcessDefinitionError(
            f"{spec.process_id}: traffic_flow requires explicit noise_std"
        )
    unknown = set(cfg) - PARAMETERS.get(spec.kind, set())
    if unknown:
        raise ProcessDefinitionError(
            f"{spec.process_id}: unknown {spec.kind} parameters: {sorted(unknown)}"
        )

    def number(value, label, *, ratio=False, nonnegative=False):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ProcessDefinitionError(
                f"{spec.process_id}: {label} must be finite numeric data"
            )
        if (ratio and not 0 <= value <= 1) or (nonnegative and value < 0):
            raise ProcessDefinitionError(
                f"{spec.process_id}: {label} is outside its declared range"
            )

    for key in set(cfg) & (UNIT_INTERVAL | NONNEGATIVE):
        number(
            cfg[key], key, ratio=key in UNIT_INTERVAL, nonnegative=key in NONNEGATIVE
        )
    for key in set(cfg) & MAPS:
        if not isinstance(cfg[key], dict):
            raise ProcessDefinitionError(f"{spec.process_id}: {key} must be an object")
        for label, value in cfg[key].items():
            number(
                value,
                key + "/" + str(label),
                nonnegative=key not in {"macro_elasticities", "macro_sensitivity"},
            )
    if "hour_factors" in cfg:
        if not isinstance(cfg["hour_factors"], list) or len(cfg["hour_factors"]) != 24:
            raise ProcessDefinitionError(
                f"{spec.process_id}: hour_factors must describe all 24 hours"
            )
        for value in cfg["hour_factors"]:
            number(value, "hour_factors", nonnegative=True)
    for key in {"repeat", "include_base_demand"} & set(cfg):
        if type(cfg[key]) is not bool:
            raise ProcessDefinitionError(f"{spec.process_id}: {key} must be boolean")
    if spec.kind == "coupled_macro":
        if not isinstance(cfg.get("factors"), list):
            raise ProcessDefinitionError(f"{spec.process_id}: factors must be an array")
        allowed = {
            "factor",
            "initial",
            "long_run",
            "persistence",
            "cross_lag",
            "loadings",
            "seasonality",
            "volatility",
            "min_value",
            "max_value",
        }
        for row in cfg["factors"]:
            if not isinstance(row, dict) or set(row) - allowed:
                raise ProcessDefinitionError(
                    f"{spec.process_id}: unknown factor parameters"
                )
            for key in {
                "initial",
                "long_run",
                "persistence",
                "min_value",
                "max_value",
            } & set(row):
                number(row[key], "factor/" + key)
            for key in ("cross_lag", "loadings"):
                mapping = row.get(key, {})
                if not isinstance(mapping, dict):
                    raise ProcessDefinitionError(
                        f"{spec.process_id}: {key} must be an object"
                    )
                for value in mapping.values():
                    number(value, key)
            for key, fields in (
                ("seasonality", {"period_sec", "amplitude", "phase"}),
                ("volatility", {"omega", "alpha", "beta", "initial_variance"}),
            ):
                mapping = row.get(key, {})
                if not isinstance(mapping, dict) or set(mapping) - fields:
                    raise ProcessDefinitionError(
                        f"{spec.process_id}: unknown factor {key} parameters"
                    )
                for value in mapping.values():
                    number(value, "factor/" + key, nonnegative=key == "volatility")
    if "volatility" in cfg:
        v = cfg["volatility"]
        if not isinstance(v, dict) or set(v) - {"omega", "alpha", "beta"}:
            raise ProcessDefinitionError(
                f"{spec.process_id}: invalid volatility parameters"
            )
        for key, value in v.items():
            number(value, "volatility/" + key, nonnegative=True)
        if (
            v.get("alpha", 0.0 if spec.kind == "traffic_flow" else 0.08)
            + v.get("beta", 0.0 if spec.kind == "traffic_flow" else 0.86)
            >= 1
        ):
            raise ProcessDefinitionError(
                f"{spec.process_id}: volatility alpha + beta must be below one"
            )
    for key in {"flow_persistence", "intensity_persistence"} & set(cfg):
        if cfg[key] >= 1:
            raise ProcessDefinitionError(f"{spec.process_id}: {key} must be below one")
    if spec.kind == "macro_signal":
        for key in {
            "initial",
            "baseline",
            "amplitude",
            "phase",
            "persistence",
            "min_value",
            "max_value",
        } & set(cfg):
            number(cfg[key], key)
        if not 0 <= cfg.get("persistence", 0.82) < 1:
            raise ProcessDefinitionError(
                f"{spec.process_id}: persistence must be in [0, 1)"
            )
        period = cfg.get("period_sec", 86400)
        if type(period) is not int or period <= 0:
            raise ProcessDefinitionError(
                f"{spec.process_id}: period_sec must be a positive integer"
            )
        initial = cfg.get("initial", cfg.get("baseline", 1.0))
        if not cfg.get("min_value", 0) <= initial <= cfg.get("max_value", float("inf")):
            raise ProcessDefinitionError(
                f"{spec.process_id}: initial value must lie within bounds"
            )
        if (
            type(cfg.get("precision", 6)) is not int
            or not 0 <= cfg.get("precision", 6) <= 12
        ):
            raise ProcessDefinitionError(
                f"{spec.process_id}: precision must be an integer in [0, 12]"
            )


def write_targets(spec, context):
    """Exclusive background states. Flow/issue events remain additive commands."""
    cfg, kind = spec.config, spec.kind
    if kind == "macro_signal":
        return ("macro:" + str(cfg.get("factor", cfg.get("factor_id", ""))),)
    if kind == "coupled_macro":
        return tuple("macro:" + row["factor"] for row in cfg["factors"])
    if kind == "institution_workload":
        ref = str(
            cfg.get("institution_ref", cfg.get("institution_id", ""))
        ).removeprefix("institution:")
        return ("institution-workload:" + ref + ":" + cfg["service_id"],)
    if kind == "market_pricing":
        return ("market-background:" + cfg["area"] + ":" + cfg["category"],)
    if kind == "market_network":
        return tuple(
            "market-background:" + area + ":" + category
            for area, cells in context.get_system("market").market.items()
            for category in cells
        )
    if kind == "traffic_flow":
        return tuple(
            "network-background:" + ref.removeprefix("network-edge:")
            for ref in cfg.get("edge_ids", cfg.get("network_edge_refs", []))
        )
    if kind == "traffic_assignment":
        return tuple(
            "traffic-background:" + ref
            for ref in context.get_system("geography").link_ids()
        )
    return ()
