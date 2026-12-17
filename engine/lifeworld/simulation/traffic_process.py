"""Background demand assignment for the versioned road graph."""

from __future__ import annotations

import hashlib
import math
import random

from ..kernel import CommandEnvelope
from .processes import ProcessContext, ProcessDecision, register_process


def _stream(ctx: ProcessContext) -> random.Random:
    material = f"{ctx.seed}:{ctx.spec.process_id}:{ctx.tick}:traffic-assignment".encode()
    return random.Random(int.from_bytes(hashlib.sha256(material).digest()[:8], "big"))


@register_process("traffic_assignment")
def traffic_assignment(ctx: ProcessContext) -> ProcessDecision:
    """Stochastic user-equilibrium approximation over a small candidate set."""
    cfg = ctx.spec.config
    stream = _stream(ctx)
    links = ctx.view.get("links") or {}
    loads = {
        link_id: float(link.get("capacity_vph", 1.0)) * float(cfg.get("background_capacity_share", 0.10))
        for link_id, link in links.items()
    }
    profile = list(cfg.get("hour_factors") or [1.0] * 24)
    hour_factor = float(profile[ctx.hour % len(profile)]) if profile else 1.0
    profile_sum = max(0.01, sum(float(value) for value in profile))
    theta = max(0.01, float(cfg.get("route_choice_theta", 0.32)))
    assigned_trips = 0.0
    for od in ctx.view.get("routes") or []:
        candidates = od.get("candidates") or []
        if not candidates:
            continue
        hourly = float(od.get("daily_trips", 0.0)) * hour_factor / profile_sum
        hourly *= max(0.0, 1.0 + stream.gauss(0.0, float(cfg.get("noise_std", 0.035))))
        best = min(float(candidate["duration_min"]) for candidate in candidates)
        weights = [math.exp(-theta * (float(candidate["duration_min"]) - best)) for candidate in candidates]
        total_weight = max(1e-9, sum(weights))
        for candidate, weight in zip(candidates, weights):
            flow = hourly * weight / total_weight
            assigned_trips += flow
            for link_id in candidate["link_path"]:
                if link_id in loads:
                    loads[link_id] += flow
    command = CommandEnvelope(
        "traffic.frame.commit",
        {
            "link_loads": loads,
            "bucket_sec": ctx.now_sec,
            "cause": f"process:{ctx.spec.process_id}",
        },
        source="system:simulation",
        aggregate_ref="traffic:city",
    )
    return ProcessDecision(
        commands=(command,),
        next_state={"last_assigned_trips_per_hour": assigned_trips, "last_hour": ctx.hour},
        sample={"assigned_trips_per_hour": assigned_trips, "link_count": len(loads), "hour_factor": hour_factor},
    )
