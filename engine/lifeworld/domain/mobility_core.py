"""Road graph, live traffic, vehicle profiles, and route estimates."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..simulation.regional_resources import RegionalResourceOwner
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, WorldEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class MobilitySystem(RegionalResourceOwner, BaseSystem):
    regional_driver_event_types = (SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED,)
    name = "mobility"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.area_base_congestion: dict[str, float] = {}
        self.effects: dict[str, dict[str, float]] = {}

    @property
    def vehicle_profiles(self):
        return self.model_parameters["vehicle_profiles"]

    def register(self) -> None:
        for event_type, handler in (
            (WorldEvents.TRAFFIC_ACCIDENT_REPORTED, self._on_accident_report),
            (
                WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED,
                self._on_repair_observation,
            ),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=5
            )
        self.ctx.bus.subscribe(
            "EnvironmentConditionChanged",
            self._on_weather,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.TRAFFIC_ACCIDENT,
            self._on_accident,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.CONSTRUCTION_STARTED,
            self._on_construction,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.CONSTRUCTION_ENDED,
            self._on_construction_ended,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.INFRASTRUCTURE_DISRUPTED,
            self._on_infrastructure_disrupted,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.INFRASTRUCTURE_RESTORED,
            self._on_infrastructure_restored,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.NATURAL_HAZARD_STARTED,
            self._on_natural_hazard,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            WorldEvents.NATURAL_HAZARD_ENDED,
            self._on_natural_hazard_ended,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "MobilityEffectCleared",
            self._on_effect_cleared,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("mobility.effect.clear", self._plan_clear_effect)
        registry.register_query("mobility.route.estimate", self._query_route)
        registry.register_query("mobility.conditions.read", self._query_conditions)

    def connect(
        self,
        origin: str,
        destination: str,
        distance_km: float,
        *,
        speed_limit_kmh: float = 45.0,
        modes: list[str] | None = None,
        road_kind: str = "urban",
    ) -> None:
        road_id = self._road_key(origin, destination)
        self.area_base_congestion.setdefault(origin, 0.1)
        self.area_base_congestion.setdefault(destination, 0.1)
        if self.ctx.has_system("networks"):
            networks = self.ctx.get_system("networks")
            if "transport:roads" not in networks.layers:
                networks.define_layer(
                    "transport:roads",
                    "transport",
                    propagation_speed=0.0125,
                    default_capacity=100,
                )
            for node_id in (origin, destination):
                if node_id not in networks.nodes:
                    networks.add_node(node_id, "place")
            networks.connect(
                f"road:{road_id}",
                "transport:roads",
                origin,
                destination,
                distance=float(distance_km),
                capacity=100.0,
                reliability=1.0,
                attributes={
                    "road_id": road_id,
                    "road_kind": road_kind,
                    "speed_limit_kmh": float(speed_limit_kmh),
                    "modes": list(modes or self.vehicle_profiles),
                },
            )

    def congestion(self, area_id: str) -> float:
        return round(
            min(
                1.5,
                self.area_base_congestion.get(area_id, 0.1)
                + sum(self.effects.get(area_id, {}).values()),
            ),
            3,
        )

    def _weather(self, area_id: str) -> str:
        if self.ctx.has_system("environment"):
            return self.ctx.get_system("environment").weather(area_id)
        raise ValueError("mobility requires an environment observation owner")

    def _weather_factor(self, area_id: str, mode: str) -> float:
        capacity = self.regional_value(area_id, "mobility_capacity")
        if capacity is not None:
            # The published regional weather impact owns this effect. Independent
            # traffic incidents remain additive; the old weather multiplier is replaced.
            return 1.0 / max(0.05, capacity)
        condition = self._weather(area_id)
        return float(self.vehicle_profiles[mode].get("weather", {}).get(condition, 1.0))

    def _on_weather(self, event: Event) -> None:
        if event.payload["dimension"] != "weather":
            return
        area = str(event.payload.get("area", ""))
        if area:
            self._announce_traffic(area, str(event.payload.get("condition", "weather")))

    def _on_accident_report(self, event: Event) -> None:
        """Apply reported obstruction; a guessed duration cannot reopen a road."""
        payload = event.payload
        area = str(payload["area"]).removeprefix("area:")
        effect_id = f"accident:{payload['report_ref']}"
        blockage = payload.get("lane_blockage_ratio")
        if blockage is None:
            blockage = self.model_parameters["effects"][
                "accident_major"
                if payload.get("severity") in {"major", "critical"}
                else "accident_minor"
            ]
        effects = self.effects.setdefault(area, {})
        if float(blockage) == 0:
            effects.pop(effect_id, None)
        else:
            effects[effect_id] = float(blockage)
        self._announce_traffic(area, "reported_road_obstruction")

    def _on_repair_observation(self, event: Event) -> None:
        """Progress alone is not proof that the road is usable again."""
        payload = event.payload
        if payload["milestone"] != "access_restored":
            return
        area = str(payload["area"]).removeprefix("area:")
        effects = self.effects.get(area, {})
        ref = str(payload["disruption_ref"])
        changed = False
        for key in (f"accident:{ref}", f"infrastructure:{ref}"):
            if key in effects:
                del effects[key]
                changed = True
        if changed:
            self._announce_traffic(area, "road_access_restored")

    def _on_accident(self, event: Event) -> None:
        area = str(event.payload.get("area", ""))
        if not area:
            return
        effect_id = f"accident:{event.payload['disruption_ref']}"
        severity = self.model_parameters["effects"][
            "accident_major"
            if event.payload.get("severity") == "major"
            else "accident_minor"
        ]
        self.effects.setdefault(area, {})[effect_id] = severity
        duration_min = int(event.payload.get("duration_min", 0))
        if duration_min > 0:
            self._schedule_clear(area, effect_id, duration_min * 60)
        self._announce_traffic(area, "accident")

    def _on_construction(self, event: Event) -> None:
        area = str(event.payload.get("area", ""))
        if not area:
            return
        effect_ref = str(event.payload.get("disruption_ref") or event.event_id)
        effect_id = f"construction:{effect_ref}"
        self.effects.setdefault(area, {})[effect_id] = self.model_parameters["effects"][
            "construction"
        ]
        duration_days = int(event.payload.get("duration_days", 0))
        if duration_days > 0:
            self._schedule_clear(area, effect_id, duration_days * 86400)
        self._announce_traffic(area, "construction")

    def _on_construction_ended(self, event: Event) -> None:
        area = str(event.payload["area"])
        disruption_ref = str(event.payload.get("disruption_ref", ""))
        effects = self.effects.get(area, {})
        targets = (
            [f"construction:{disruption_ref}"]
            if disruption_ref
            else [key for key in effects if key.startswith("construction:")]
        )
        for effect_id in targets:
            effects.pop(effect_id, None)
        self._announce_traffic(area, "construction_ended")

    def _on_public_event(self, event: Event) -> None:
        areas = event.payload.get("nearby_areas") or [event.payload["area"]]
        event_ref = str(event.payload["event_ref"])
        attendance = max(0, int(event.payload.get("attendance", 0)))
        effect = min(
            self.model_parameters["effects"]["public_max"],
            self.model_parameters["effects"]["public_base"]
            + attendance / self.model_parameters["effects"]["public_attendee_scale"],
        )
        for area in areas:
            effect_id = f"public:{event_ref}:{area}"
            self.effects.setdefault(str(area), {})[effect_id] = effect
            self._announce_traffic(str(area), "public_event")

    def _on_public_event_ended(self, event: Event) -> None:
        areas = event.payload.get("nearby_areas") or [event.payload["area"]]
        event_ref = str(event.payload["event_ref"])
        for area in areas:
            self.effects.get(str(area), {}).pop(f"public:{event_ref}:{area}", None)
            self._announce_traffic(str(area), "public_event_ended")

    def _on_infrastructure_disrupted(self, event: Event) -> None:
        affects = set(str(item) for item in event.payload.get("affects", ()))
        kind = str(event.payload["kind"])
        if affects and not affects & {"mobility", "transport", "roads", "transit"}:
            return
        if not affects and kind not in {
            "road",
            "bridge",
            "tunnel",
            "rail",
            "transit",
            "traffic_control",
        }:
            return
        area = str(event.payload["area"])
        effect_id = f"infrastructure:{event.payload['disruption_ref']}"
        severity = str(event.payload.get("severity", "medium"))
        self.effects.setdefault(area, {})[effect_id] = self.model_parameters[
            "effects"
        ].get(
            "infrastructure_" + severity,
            self.model_parameters["effects"]["infrastructure_default"],
        )
        duration_sec = int(event.payload.get("duration_sec", 0))
        if duration_sec > 0:
            self._schedule_clear(area, effect_id, duration_sec)
        self._announce_traffic(area, f"infrastructure_{kind}")

    def _on_infrastructure_restored(self, event: Event) -> None:
        area = str(event.payload["area"])
        effect_id = f"infrastructure:{event.payload['disruption_ref']}"
        self.effects.get(area, {}).pop(effect_id, None)
        self._announce_traffic(area, "infrastructure_restored")

    def _on_natural_hazard(self, event: Event) -> None:
        affects = set(str(item) for item in event.payload.get("affects", ()))
        if affects and not affects & {"mobility", "transport", "roads", "transit"}:
            return
        area = str(event.payload["area"])
        if self.ctx.has_system("simulation"):
            host = self.ctx.get_system("simulation")
            if (
                host.regional_impact_layers.meso_enabled
                and host.regional_areas_for_place(area)
                and set(host.regional_areas_for_place(area))
                & set(host.regional_impact_profiles)
            ):
                return
        effect_id = f"hazard:{event.payload['hazard_ref']}"
        severity = str(event.payload.get("severity", "major"))
        self.effects.setdefault(area, {})[effect_id] = self.model_parameters[
            "effects"
        ].get("hazard_" + severity, self.model_parameters["effects"]["hazard_default"])
        duration_sec = int(event.payload.get("duration_sec", 0))
        if duration_sec > 0:
            self._schedule_clear(area, effect_id, duration_sec)
        self._announce_traffic(area, f"natural_hazard_{event.payload['kind']}")

    def _on_natural_hazard_ended(self, event: Event) -> None:
        area = str(event.payload["area"])
        self.effects.get(area, {}).pop(f"hazard:{event.payload['hazard_ref']}", None)
        self._announce_traffic(area, "natural_hazard_ended")

    def _on_concert(self, event: Event) -> None:
        for area in event.payload.get("nearby_areas", [event.payload.get("area")]):
            if not area:
                continue
            event_ref = str(event.payload.get("event_ref") or event.causal_chain_id)
            effect_id = f"concert:{event_ref}:{area}"
            self.effects.setdefault(area, {})[effect_id] = self.model_parameters[
                "effects"
            ]["concert"]
            self._announce_traffic(area, "concert")

    def _on_concert_ended(self, event: Event) -> None:
        for area in event.payload.get("nearby_areas", [event.payload.get("area")]):
            if not area:
                continue
            effects = self.effects.get(area, {})
            event_ref = str(event.payload.get("event_ref", ""))
            targets = (
                [f"concert:{event_ref}:{area}"]
                if event_ref
                else [key for key in effects if key.startswith("concert:")]
            )
            for effect_id in targets:
                effects.pop(effect_id, None)
            self._announce_traffic(area, "concert_ended")

    def _schedule_clear(self, area: str, effect_id: str, delay_sec: int) -> None:
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                due_sec=self.ctx.clock.seconds() + max(1, delay_sec),
                command=CommandEnvelope(
                    "mobility.effect.clear",
                    {"area": area, "effect_id": effect_id},
                    source="system:mobility",
                    aggregate_ref=f"traffic:{area}",
                ),
                owner_system=self.name,
                priority=30,
                dedupe_key=f"clear:{effect_id}",
            )
        )

    def _plan_clear_effect(self, command: CommandEnvelope) -> CommandPlan:
        area = str(command.payload.get("area", ""))
        effect_id = str(command.payload.get("effect_id", ""))
        if not area or not effect_id:
            raise CommandRejected("invalid_effect", "area and effect_id are required")
        return CommandPlan(
            result={"cleared": effect_id},
            events=(
                Event(
                    "MobilityEffectCleared",
                    {"area": area, "effect_id": effect_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"traffic:{area}",),
        )

    def _on_effect_cleared(self, event: Event) -> None:
        area = str(event.payload.get("area", ""))
        self.effects.get(area, {}).pop(str(event.payload.get("effect_id", "")), None)
        self._announce_traffic(area, "restriction_cleared")

    def _announce_traffic(self, area: str, cause: str) -> None:
        congestion = self.congestion(area)
        self._publish(
            Event(
                SystemEvents.TRAFFIC_CHANGED,
                {
                    "area": area,
                    "congestion": congestion,
                    "cause": cause,
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )

    def _query_route(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        spatial = self.ctx.get_system("spatial")
        origin = spatial.require_place(
            str(payload.get("origin", "")), actor_ref=actor_ref
        )
        destination = spatial.require_place(
            str(payload.get("destination", payload.get("dest", ""))),
            actor_ref=actor_ref,
        )
        return self.estimate_route(
            origin,
            destination,
            mode=str(payload.get("mode", "car")),
        )

    def _query_conditions(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        area = self.ctx.get_system("spatial").require_place(
            str(payload.get("area", "")), actor_ref=actor_ref
        )
        return {
            "area": area,
            "congestion": self.congestion(area),
            "weather": self._weather(area),
            "active_disruptions": len(self.effects.get(area, {})),
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "area_base_congestion": self.area_base_congestion,
            "effects": self.effects,
            "regional_inputs": self.regional_snapshot(),
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.regional_restore(state)
        self.area_base_congestion = {
            str(key): float(value)
            for key, value in state.get("area_base_congestion", {}).items()
        }
        self.effects = deepcopy(state.get("effects", {}))

    @staticmethod
    def _road_key(origin: str, destination: str) -> str:
        return "|".join(sorted((origin, destination)))
