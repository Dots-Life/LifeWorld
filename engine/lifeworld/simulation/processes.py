"""Pure, deterministic mesoscopic process models.

These models represent populations and background load, not hidden agents.  A
model sees only a narrow domain view assembled by the engine and returns normal
kernel commands.  It never mutates the world directly.
"""

from __future__ import annotations

import hashlib
import math
import random
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.causality import causal_envelope_from_payload
from ..kernel import CommandEnvelope

_IMMEDIATE_PROCESS_KINDS = {
    "external_observation",
    "policy_transition",
}


class ProcessDefinitionError(ValueError):
    """Raised when a world-dynamics declaration is unsafe or malformed."""


@dataclass(frozen=True)
class ProcessSpec:
    process_id: str
    kind: str
    interval_sec: int
    start_sec: int = 0
    enabled: bool = True
    config: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ProcessSpec":
        if not isinstance(value, dict):
            raise ProcessDefinitionError("background process must be an object")
        removed = sorted(
            {"id", "batch_interval_sec", "update_interval_sec"} & set(value)
        )
        if removed:
            raise ProcessDefinitionError(
                "background process uses removed fields: " + ", ".join(removed)
            )
        process_id = value.get("process_id")
        kind = value.get("kind")
        if (
            not isinstance(process_id, str)
            or not process_id
            or process_id != process_id.strip()
            or not isinstance(kind, str)
            or not kind
            or kind != kind.strip()
        ):
            raise ProcessDefinitionError(
                "process_id and kind must be exact non-empty strings"
            )
        if kind == "root_event":
            raise ProcessDefinitionError(
                f"{process_id}: root_event is removed; Task declarations cannot "
                "author Event occurrences"
            )
        if kind == "external_observation":
            raise ProcessDefinitionError(
                f"{process_id}: external_observation is engine-generated and "
                "cannot be declared in world_dynamics"
            )
        interval = value.get("interval_sec", 3600)
        if isinstance(interval, bool) or not isinstance(interval, int) or interval <= 0:
            raise ProcessDefinitionError(
                f"{process_id}: interval_sec must be a positive integer"
            )
        default_start = 0 if kind in _IMMEDIATE_PROCESS_KINDS else interval
        start = value.get("start_sec", default_start)
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise ProcessDefinitionError(
                f"{process_id}: start_sec must be a non-negative integer"
            )
        enabled = value.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ProcessDefinitionError(f"{process_id}: enabled must be a boolean")
        metadata = {
            "process_id",
            "kind",
            "interval_sec",
            "start_sec",
            "enabled",
        }
        config = {key: item for key, item in value.items() if key not in metadata}
        return cls(
            process_id,
            kind,
            interval,
            start,
            enabled,
            config,
        )

    @classmethod
    def external_observation(
        cls,
        *,
        process_id: str,
        start_sec: int,
        event_type: str,
        payload: dict[str, Any],
    ) -> "ProcessSpec":
        """Build the compiler-only one-shot external observation process."""
        if (
            not isinstance(process_id, str)
            or not process_id
            or process_id != process_id.strip()
        ):
            raise ProcessDefinitionError(
                "external observation process_id must be an exact non-empty string"
            )
        if (
            isinstance(start_sec, bool)
            or not isinstance(start_sec, int)
            or start_sec < 0
        ):
            raise ProcessDefinitionError(
                f"{process_id}: start_sec must be a non-negative integer"
            )
        if (
            not isinstance(event_type, str)
            or not event_type
            or event_type != event_type.strip()
        ):
            raise ProcessDefinitionError(
                f"{process_id}: event_type must be an exact non-empty string"
            )
        if not isinstance(payload, dict):
            raise ProcessDefinitionError(
                f"{process_id}: payload must be an explicit object"
            )
        if any(not isinstance(key, str) for key in payload):
            raise ProcessDefinitionError(
                f"{process_id}: payload field names must be strings"
            )
        if causal_envelope_from_payload(payload) is None:
            raise ProcessDefinitionError(
                f"{process_id}: external observation requires a causal envelope"
            )
        return cls(
            process_id=process_id,
            kind="external_observation",
            interval_sec=1,
            start_sec=start_sec,
            enabled=True,
            config={"event_type": event_type, "payload": dict(payload)},
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "process_id": self.process_id,
            "kind": self.kind,
            "interval_sec": self.interval_sec,
            "start_sec": self.start_sec,
            "enabled": self.enabled,
            "config": self.config,
        }


@dataclass(frozen=True)
class ProcessContext:
    spec: ProcessSpec
    now_sec: int
    tick: int
    hour: int
    weekday: int
    seed: int
    state: dict[str, Any]
    macro: dict[str, float]
    view: dict[str, Any]


@dataclass(frozen=True)
class ProcessDecision:
    commands: tuple[CommandEnvelope, ...] = ()
    next_state: dict[str, Any] = field(default_factory=dict)
    sample: dict[str, Any] = field(default_factory=dict)
    next_interval_sec: int | None = None
    disable: bool = False


ProcessEvaluator = Callable[[ProcessContext], ProcessDecision]
_REGISTRY: dict[str, ProcessEvaluator] = {}


def register_process(kind: str):
    def decorate(function: ProcessEvaluator) -> ProcessEvaluator:
        _REGISTRY[kind] = function
        return function

    return decorate


def evaluator_for(kind: str) -> ProcessEvaluator:
    try:
        return _REGISTRY[kind]
    except KeyError as exc:
        raise ProcessDefinitionError(
            f"unknown background process kind: {kind}"
        ) from exc


def known_process_kinds() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def external_observation_payload(
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Keep an authored observation exactly equal to its compiled node payload."""
    return dict(payload)


def _rng(ctx: ProcessContext) -> random.Random:
    raw = f"{ctx.seed}:{ctx.spec.process_id}:{ctx.tick}".encode()
    return random.Random(int(hashlib.sha256(raw).hexdigest()[:16], 16))


def _poisson(stream: random.Random, mean: float) -> int:
    mean = max(0.0, float(mean))
    if mean == 0:
        return 0
    if mean > 30:
        return max(0, int(round(stream.gauss(mean, math.sqrt(mean)))))
    threshold = math.exp(-mean)
    product = 1.0
    count = 0
    while product > threshold:
        count += 1
        product *= stream.random()
    return count - 1


def _weighted_quantity(stream: random.Random, distribution: Any) -> int:
    if not distribution:
        return 1
    if isinstance(distribution, (int, float)):
        return max(0, int(round(distribution)))
    if isinstance(distribution, dict) and distribution.get("kind") == "uniform":
        return stream.randint(
            int(distribution.get("min", 1)), int(distribution.get("max", 1))
        )
    rows = distribution.items() if isinstance(distribution, dict) else distribution
    values: list[tuple[int, float]] = []
    for value, weight in rows:
        values.append((int(value), max(0.0, float(weight))))
    total = sum(weight for _, weight in values)
    if total <= 0:
        return 1
    point = stream.random() * total
    for value, weight in values:
        point -= weight
        if point <= 0:
            return max(0, value)
    return max(0, values[-1][0])


def _profile(ctx: ProcessContext, config: dict[str, Any]) -> float:
    hourly = config.get("hour_profile") or {}
    weekdays = config.get("weekday_profile") or {}
    value = float(hourly.get(str(ctx.hour), hourly.get(ctx.hour, 1.0)))
    value *= float(weekdays.get(str(ctx.weekday), weekdays.get(ctx.weekday, 1.0)))
    return max(0.0, value)


def _macro_multiplier(ctx: ProcessContext, config: dict[str, Any]) -> float:
    value = 1.0
    elasticities = (
        config.get("macro_elasticities") or config.get("macro_sensitivity") or {}
    )
    for factor, elasticity in elasticities.items():
        if factor not in ctx.macro:
            raise ProcessDefinitionError(
                f"{ctx.spec.process_id}: unpublished macro dependency {factor}"
            )
        level = float(ctx.macro[factor])
        if not math.isfinite(level) or level <= 0:
            raise ProcessDefinitionError(
                f"{ctx.spec.process_id}: macro dependency {factor} must be positive and finite"
            )
        value *= level ** float(elasticity)
    return max(0.0, value)


def _target(value: str, expected: str) -> str:
    prefix = f"{expected}:"
    return value[len(prefix) :] if value.startswith(prefix) else value


@register_process("macro_signal")
def macro_signal(ctx: ProcessContext) -> ProcessDecision:
    """Persistent mean-reverting signal with clustered stochastic volatility."""

    cfg = ctx.spec.config
    factor = str(cfg.get("factor", cfg.get("factor_id", ""))).strip()
    if not factor:
        raise ProcessDefinitionError(f"{ctx.spec.process_id}: macro factor is required")
    stream = _rng(ctx)
    baseline = float(cfg.get("baseline", cfg.get("initial", 1.0)))
    amplitude = float(cfg.get("amplitude", 0.0))
    period = int(cfg.get("period_sec", 86400))
    phase = float(cfg.get("phase", 0.0))
    seasonal = amplitude * math.sin(2 * math.pi * ctx.now_sec / period + phase)
    target = (baseline + seasonal) * _profile(ctx, cfg)
    persistence = float(cfg.get("persistence", 0.82))
    volatility = dict(cfg.get("volatility") or {})
    long_run_std = max(0.0, float(cfg.get("noise_std", 0.0)))
    alpha = float(volatility.get("alpha", 0.08))
    beta = float(volatility.get("beta", 0.86))
    omega = max(
        0.0,
        float(
            volatility.get("omega", long_run_std * long_run_std * (1.0 - alpha - beta))
        ),
    )
    prior_variance = max(
        0.0, float(ctx.state.get("variance", long_run_std * long_run_std))
    )
    prior_innovation = float(ctx.state.get("innovation", 0.0))
    variance = omega + alpha * prior_innovation**2 + beta * prior_variance
    innovation = math.sqrt(max(0.0, variance)) * stream.gauss(0.0, 1.0)
    previous = float(ctx.state.get("last_value", target))
    value = target + persistence * (previous - target) + innovation
    value = min(float(cfg.get("max_value", float("inf"))), value)
    value = max(float(cfg.get("min_value", 0.0)), value)
    value = round(value, int(cfg.get("precision", 6)))
    command = CommandEnvelope(
        "simulation.macro.set",
        {"factor": factor, "value": value, "process_id": ctx.spec.process_id},
        source="system:simulation",
        aggregate_ref=f"macro:{factor}",
    )
    return ProcessDecision(
        (command,),
        {"last_value": value, "variance": variance, "innovation": innovation},
        {
            "baseline": baseline,
            "seasonal": seasonal,
            "target": target,
            "innovation": innovation,
            "conditional_variance": variance,
            "value": value,
        },
    )


@register_process("aggregate_demand")
def aggregate_demand(ctx: ProcessContext) -> ProcessDecision:
    cfg = ctx.spec.config
    stream = _rng(ctx)
    hourly_rate = float(
        cfg.get("base_rate_per_hour", cfg.get("arrival_rate_per_hour", 0.0))
    )
    target_mean = hourly_rate * ctx.spec.interval_sec / 3600
    target_mean *= _profile(ctx, cfg) * _macro_multiplier(ctx, cfg)
    market = ctx.view.get("market") or {}
    elasticity = float(cfg.get("price_elasticity", 0.0))
    base_price = max(0.01, float(market.get("base_price", 1.0)))
    current_price = max(0.01, float(market.get("current_price", base_price)))
    target_mean *= (current_price / base_price) ** elasticity
    persistence = float(cfg.get("intensity_persistence", 0.76))
    shock_std = max(0.0, float(cfg.get("intensity_noise_std", 0.18)))
    prior_gap = float(ctx.state.get("log_intensity_gap", 0.0))
    innovation = stream.gauss(0.0, shock_std)
    log_intensity_gap = persistence * prior_gap + innovation
    mean = target_mean * math.exp(log_intensity_gap - 0.5 * shock_std * shock_std)
    arrivals = _poisson(stream, mean)
    quantities = [
        _weighted_quantity(stream, cfg.get("quantity_distribution"))
        for _ in range(arrivals)
    ]
    quantity = sum(quantities)
    commands: tuple[CommandEnvelope, ...] = ()
    target_ref = str(cfg.get("target_ref", ""))
    if quantity and target_ref:
        if target_ref.startswith("resource-account:"):
            account_ref = _target(target_ref, "resource-account")
            resource_id, separator, holder_ref = account_ref.partition("|")
            if not separator:
                raise ProcessDefinitionError(
                    f"{ctx.spec.process_id}: resource account must be resource|holder"
                )
            commands = (
                CommandEnvelope(
                    "resource.retire",
                    {
                        "resource_id": resource_id,
                        "holder_ref": holder_ref,
                        "amount": quantity,
                        "reason": "aggregate background demand",
                    },
                    actor_ref=holder_ref,
                    source="system:simulation",
                    aggregate_ref=target_ref,
                ),
            )
        else:
            commands = (
                CommandEnvelope(
                    "inventory.background.consume",
                    {
                        "entity_id": _target(target_ref, "inventory"),
                        "quantity": quantity,
                        "process_id": ctx.spec.process_id,
                    },
                    source="system:simulation",
                    aggregate_ref=target_ref,
                ),
            )
    cumulative = int(ctx.state.get("cumulative_quantity", 0)) + quantity
    return ProcessDecision(
        commands,
        {
            **ctx.state,
            "cumulative_quantity": cumulative,
            "last_arrivals": arrivals,
            "log_intensity_gap": log_intensity_gap,
            "last_innovation": innovation,
        },
        {
            "target_mean": target_mean,
            "mean": mean,
            "intensity_innovation": innovation,
            "arrivals": arrivals,
            "quantities": quantities,
            "quantity": quantity,
        },
    )


@register_process("supply_arrival")
def supply_arrival(ctx: ProcessContext) -> ProcessDecision:
    cfg = ctx.spec.config
    stream = _rng(ctx)
    previous_disrupted = bool(ctx.state.get("disrupted", False))
    if previous_disrupted:
        disrupted = stream.random() >= float(cfg.get("recovery_probability", 0.35))
    else:
        disrupted = stream.random() < float(cfg.get("disruption_probability", 0.02))
    arrived = not disrupted and stream.random() <= float(cfg.get("reliability", 1.0))
    quantity = (
        _weighted_quantity(
            stream, cfg.get("quantity_distribution", cfg.get("quantity", 1))
        )
        if arrived
        else 0
    )
    commands: tuple[CommandEnvelope, ...] = ()
    target_ref = str(cfg.get("target_ref", ""))
    if quantity and target_ref:
        commands = (
            CommandEnvelope(
                "inventory.restock",
                {
                    "entity_id": _target(target_ref, "inventory"),
                    "quantity": quantity,
                    "process_id": ctx.spec.process_id,
                },
                source="system:simulation",
                aggregate_ref=target_ref,
            ),
        )
    return ProcessDecision(
        commands,
        {
            **ctx.state,
            "cumulative_quantity": int(ctx.state.get("cumulative_quantity", 0))
            + quantity,
            "last_arrived": arrived,
            "disrupted": disrupted,
        },
        {
            "arrived": arrived,
            "quantity": quantity,
            "disrupted": disrupted,
            "previous_disrupted": previous_disrupted,
        },
    )


@register_process("market_pricing")
def market_pricing(ctx: ProcessContext) -> ProcessDecision:
    cfg = ctx.spec.config
    stream = _rng(ctx)
    cell = ctx.view.get("market") or {}
    alpha = min(1.0, max(0.0, float(cfg.get("ema_alpha", 0.25))))
    desired_demand = float(cfg.get("base_demand", cell.get("demand", 1)))
    desired_supply = float(cfg.get("base_supply", cell.get("supply", 1)))
    desired_demand *= _profile(ctx, cfg) * _macro_multiplier(ctx, cfg)
    desired_supply *= max(0.01, float(cfg.get("supply_factor", 1.0)))
    desired_demand *= max(
        0.0, 1 + stream.gauss(0, float(cfg.get("demand_noise_std", 0.0)))
    )
    old_demand = float(ctx.state.get("ema_demand", cell.get("demand", desired_demand)))
    old_supply = float(ctx.state.get("ema_supply", cell.get("supply", desired_supply)))
    demand = max(0.0, old_demand * (1 - alpha) + desired_demand * alpha)
    supply = max(1.0, old_supply * (1 - alpha) + desired_supply * alpha)
    area = str(cfg.get("area", cell.get("area", "")))
    category = str(cfg.get("category", cell.get("category", "")))
    command = CommandEnvelope(
        "market.pressure.background.set",
        {
            "area": area,
            "category": category,
            "demand": demand,
            "supply": supply,
            "cause": f"process:{ctx.spec.process_id}",
        },
        source="system:simulation",
        aggregate_ref=f"market:{area}:{category}",
    )
    return ProcessDecision(
        (command,),
        {"ema_demand": demand, "ema_supply": supply},
        {
            "desired_demand": desired_demand,
            "desired_supply": desired_supply,
            "demand": demand,
            "supply": supply,
        },
    )


@register_process("traffic_flow")
def traffic_flow(ctx: ProcessContext) -> ProcessDecision:
    cfg = ctx.spec.config
    stream = _rng(ctx)
    edges = ctx.view.get("edges") or {}
    target_flow = float(cfg.get("base_flow", cfg.get("base_flow_per_hour", 0.0)))
    target_flow *= _profile(ctx, cfg) * _macro_multiplier(ctx, cfg)
    persistence = float(cfg.get("flow_persistence", 0.82))
    prior_gap = float(ctx.state.get("log_flow_gap", 0.0))
    noise = float(cfg["noise_std"])
    volatility = cfg.get("volatility", {})
    alpha, beta = (
        float(volatility.get("alpha", 0.0)),
        float(volatility.get("beta", 0.0)),
    )
    prior_var = max(0.0, float(ctx.state.get("variance", noise * noise)))
    prior_eps = float(ctx.state.get("innovation", 0.0))
    variance = (
        float(volatility.get("omega", noise * noise * (1 - alpha - beta)))
        + alpha * prior_eps * prior_eps
        + beta * prior_var
    )
    innovation = math.sqrt(variance) * stream.gauss(0.0, 1.0)
    log_flow_gap = persistence * prior_gap + innovation
    flow = max(0.0, target_flow * math.exp(log_flow_gap))
    edge_ids = list(cfg.get("edge_ids") or cfg.get("network_edge_refs") or edges.keys())
    distribution = cfg.get("edge_weights") or {}
    background_loads = {}
    for edge_id in edge_ids:
        edge_id = _target(str(edge_id), "network-edge")
        edge = edges.get(edge_id)
        if not edge:
            continue
        share = float(distribution.get(edge_id, 1.0))
        background_loads[edge_id] = max(0.0, flow * share)
    command = CommandEnvelope(
        "network.frame.commit",
        {
            "edges": {
                edge_id: {"load": load, "component": "background"}
                for edge_id, load in sorted(background_loads.items())
            },
            "bucket_sec": ctx.now_sec,
            "cause": f"process:{ctx.spec.process_id}",
        },
        source="system:simulation",
        aggregate_ref="network:transport",
    )
    return ProcessDecision(
        commands=(command,),
        next_state={
            **ctx.state,
            "last_flow": flow,
            "log_flow_gap": log_flow_gap,
            "variance": variance,
            "innovation": innovation,
        },
        sample={
            "target_flow": target_flow,
            "flow": flow,
            "innovation": innovation,
            "conditional_variance": variance,
            "edge_count": len(background_loads),
        },
    )


@register_process("institution_workload")
def institution_workload(ctx: ProcessContext) -> ProcessDecision:
    cfg = ctx.spec.config
    stream = _rng(ctx)
    service = ctx.view.get("service") or {}
    target_rate = float(cfg.get("arrival_rate_per_hour", 0.0))
    target_rate *= _profile(ctx, cfg) * _macro_multiplier(ctx, cfg)
    persistence = min(0.995, max(0.0, float(cfg.get("intensity_persistence", 0.80))))
    shock = stream.gauss(0.0, float(cfg.get("intensity_noise_std", 0.12)))
    prior_log_rate = float(
        ctx.state.get("arrival_log_intensity", math.log(max(1e-9, target_rate)))
    )
    log_rate = (
        persistence * prior_log_rate
        + (1 - persistence) * math.log(max(1e-9, target_rate))
        + shock
    )
    arrival_rate = math.exp(log_rate)
    arrivals = _poisson(stream, arrival_rate * ctx.spec.interval_sec / 3600)
    service_rate = cfg.get("service_rate_per_hour")
    if service_rate is None:
        capacity = float(service.get("capacity", 1))
        duration = max(1.0, float(service.get("duration_sec", 3600)))
        service_rate = capacity * 3600 / duration
    window = ctx.view["service_window"]
    capacity = max(1, int(service["capacity"]))
    duration = max(1, int(service["duration_sec"]))
    capacity_seconds = float(window["capacity_seconds"])
    queue_before = max(
        0, int(service.get("background_queue", ctx.state.get("queue", 0)))
    )
    possible = capacity_seconds / duration + float(
        ctx.state.get("unused_service_fraction", 0)
    )
    potential = _poisson(
        stream, float(service_rate) * capacity_seconds / capacity / 3600
    )
    completions = min(queue_before + arrivals, potential, int(possible))
    queue_after = max(0, queue_before + arrivals - completions)
    institution_id = _target(
        str(cfg.get("institution_ref", cfg.get("institution_id", ""))), "institution"
    )
    service_id = str(cfg.get("service_id", ""))
    command = CommandEnvelope(
        "institution.workload.adjust",
        {
            "institution_id": institution_id,
            "service_id": service_id,
            "arrivals": arrivals,
            "completions": completions,
            "process_id": ctx.spec.process_id,
        },
        source="system:simulation",
        aggregate_ref=f"institution:{institution_id}",
    )
    return ProcessDecision(
        (command,),
        {
            **ctx.state,
            "last_arrivals": arrivals,
            "last_completions": completions,
            "unused_service_fraction": possible - int(possible),
            "queue": queue_after,
            "arrival_log_intensity": log_rate,
        },
        {
            "target_rate": target_rate,
            "arrival_rate": arrival_rate,
            "arrivals": arrivals,
            "completions": completions,
            "queue_before": queue_before,
            "queue_after": queue_after,
        },
    )


@register_process("risk_hazard")
def risk_hazard(ctx: ProcessContext) -> ProcessDecision:
    """Open recoverable incidents from an intensity, never from agent actions."""
    cfg = ctx.spec.config
    stream = _rng(ctx)
    rate = max(0.0, float(cfg.get("rate_per_hour", 0.0)))
    probability = cfg.get("probability_per_interval")
    if probability is None:
        probability = 1 - math.exp(-rate * ctx.spec.interval_sec / 3600)
    probability = max(0.0, min(1.0, float(probability)))
    happened = stream.random() < probability
    commands: tuple[CommandEnvelope, ...] = ()
    incident_id = f"{ctx.spec.process_id}:{ctx.tick}"
    if happened:
        commands = (
            CommandEnvelope(
                "risk.incident.open",
                {
                    "incident_id": incident_id,
                    "kind": str(
                        cfg.get(
                            "incident_kind",
                            cfg.get("hazard_kind", "service_disruption"),
                        )
                    ),
                    "area": str(cfg.get("area", "")),
                    "severity": str(cfg.get("severity", "medium")),
                    "affects": list(cfg.get("affects") or []),
                    "detail": str(cfg.get("detail", "")),
                    "source_event": f"simulation:{ctx.spec.process_id}:{ctx.tick}",
                    "recovery_after_sec": int(cfg.get("recovery_after_sec", 0)),
                },
                source="system:simulation",
                aggregate_ref=f"risk:{incident_id}",
            ),
        )
    return ProcessDecision(
        commands,
        {
            "incident_count": int(ctx.state.get("incident_count", 0)) + int(happened),
            "last_incident_id": incident_id if happened else "",
        },
        {
            "probability": probability,
            "happened": happened,
            "incident_id": incident_id if happened else "",
        },
    )


@register_process("information_publication")
def information_publication(ctx: ProcessContext) -> ProcessDecision:
    """Publish time-aware authoritative observations with optional stochastic cadence."""
    cfg = ctx.spec.config
    stream = _rng(ctx)
    probability = max(0.0, min(1.0, float(cfg.get("probability_per_interval", 1.0))))
    published = stream.random() < probability
    commands: tuple[CommandEnvelope, ...] = ()
    observation_id = f"{ctx.spec.process_id}:{ctx.tick}"
    if published:
        valid_for = int(cfg.get("valid_for_sec", 0))
        payload = {
            "observation_id": observation_id,
            "source_ref": str(cfg.get("source_ref", "")),
            "topic": str(cfg.get("topic", "")),
            "payload": dict(cfg.get("payload") or {}),
            "area": str(cfg.get("area", "")),
        }
        if valid_for > 0:
            payload["valid_until_sec"] = ctx.now_sec + valid_for
        commands = (
            CommandEnvelope(
                "information.observation.publish",
                payload,
                source="system:simulation",
                aggregate_ref=f"information:{observation_id}",
            ),
        )
    return ProcessDecision(
        commands,
        {
            "publication_count": int(ctx.state.get("publication_count", 0))
            + int(published)
        },
        {
            "probability": probability,
            "published": published,
            "observation_id": observation_id if published else "",
        },
    )


@register_process("resource_flow")
def resource_flow(ctx: ProcessContext) -> ProcessDecision:
    """Issue or retire aggregate capacity, budget, rights, energy, or other resources."""
    cfg = ctx.spec.config
    stream = _rng(ctx)
    account_ref = _target(str(cfg.get("target_ref", "")), "resource-account")
    resource_id, separator, holder_ref = account_ref.partition("|")
    if not separator:
        raise ProcessDefinitionError(
            f"{ctx.spec.process_id}: resource account must be resource|holder"
        )
    amount = _weighted_quantity(
        stream,
        cfg.get("quantity_distribution", cfg.get("amount", 1)),
    )
    direction = str(cfg.get("direction", "issue"))
    if direction not in {"issue", "retire"}:
        raise ProcessDefinitionError(
            f"{ctx.spec.process_id}: resource direction must be issue or retire"
        )
    account = ctx.view.get("resource_account") or {}
    if direction == "retire":
        available = max(0, int(account.get("balance", 0)) - int(account.get("held", 0)))
        amount = min(amount, available)
    commands: tuple[CommandEnvelope, ...] = ()
    if amount > 0:
        commands = (
            CommandEnvelope(
                f"resource.{direction}",
                {
                    "resource_id": resource_id,
                    "holder_ref": holder_ref,
                    "amount": amount,
                    "reason": str(cfg.get("reason", "aggregate resource flow")),
                },
                actor_ref=holder_ref,
                source="system:simulation",
                aggregate_ref=f"resource-account:{account_ref}",
            ),
        )
    signed = amount if direction == "issue" else -amount
    return ProcessDecision(
        commands,
        {"cumulative_net": int(ctx.state.get("cumulative_net", 0)) + signed},
        {"direction": direction, "amount": amount, "signed_amount": signed},
    )


@register_process("policy_transition")
def policy_transition(ctx: ProcessContext) -> ProcessDecision:
    """Activate a versioned policy at a declared world time."""
    cfg = ctx.spec.config
    if ctx.state.get("applied"):
        return ProcessDecision(
            next_state=dict(ctx.state),
            sample={"skipped": "already_applied"},
            disable=True,
        )
    policy = dict(cfg.get("policy") or cfg)
    command = CommandEnvelope(
        "policy.register",
        {
            "policy_id": str(policy.get("policy_id", "")),
            "name": str(policy.get("name", "")),
            "kind": str(policy.get("policy_kind", policy.get("kind", ""))),
            "jurisdiction": str(policy.get("jurisdiction", "*")),
            "effective_from": str(policy.get("effective_from", "")),
            "effective_until": str(policy.get("effective_until", "")),
            "rules": dict(policy.get("rules") or {}),
            "source_ref": str(policy.get("source_ref", "system:simulation")),
            "version": int(policy.get("version", 1)),
        },
        source="system:simulation",
        aggregate_ref=f"policy:{policy.get('policy_id', '')}",
    )
    return ProcessDecision(
        (command,),
        {"applied": True},
        {"policy_id": policy.get("policy_id"), "version": policy.get("version", 1)},
        disable=True,
    )


@register_process("network_diffusion")
def network_diffusion(ctx: ProcessContext) -> ProcessDecision:
    """Inject a real network signal whose arrival follows route load and reliability."""
    cfg = ctx.spec.config
    signal_id = f"{ctx.spec.process_id}:{ctx.tick}"
    command = CommandEnvelope(
        "network.signal.propagate",
        {
            "signal_id": signal_id,
            "layer_id": str(cfg.get("layer_id", "")),
            "origin_ref": str(cfg.get("origin_ref", "")),
            "target_refs": list(cfg.get("target_refs") or []),
            "topic": str(cfg.get("topic", "notice")),
            "payload": dict(cfg.get("payload") or {}),
            "confidence": float(cfg.get("confidence", 1.0)),
        },
        source="system:simulation",
        aggregate_ref=f"network-signal:{signal_id}",
    )
    return ProcessDecision(
        (command,),
        {"signal_count": int(ctx.state.get("signal_count", 0)) + 1},
        {"signal_id": signal_id, "target_count": len(cfg.get("target_refs") or [])},
        disable=not bool(cfg.get("repeat", False)),
    )


@register_process("external_observation")
def external_observation(ctx: ProcessContext) -> ProcessDecision:
    """Publish one compiler-owned observation; never accept Task-authored rows."""
    if bool(ctx.state.get("fired")):
        return ProcessDecision(
            next_state=dict(ctx.state),
            sample={"skipped": "already_fired"},
            disable=True,
        )
    cfg = ctx.spec.config
    event_type = cfg["event_type"]
    payload = external_observation_payload(dict(cfg["payload"]))
    if causal_envelope_from_payload(payload) is None:
        raise ProcessDefinitionError(
            f"{ctx.spec.process_id}: external observation requires a causal envelope"
        )
    command = CommandEnvelope(
        "kernel.publish_event",
        {
            "event_type": event_type,
            "payload": payload,
            "source": "system:external-driver",
            "category": "world",
        },
        source="system:external-driver",
    )
    return ProcessDecision(
        (command,),
        {"fired": True},
        {"fired": True},
        disable=True,
    )


# Register the coupled scientific models after the base registry is defined.
from . import scientific_processes as _scientific_processes  # noqa: E402,F401
