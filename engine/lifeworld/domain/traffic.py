"""Dynamic road demand, link loads, and congestion projections."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected


class TrafficSystem(BaseSystem):
    name = "traffic"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.link_loads: dict[str, float] = {}
        self.background_loads: dict[str, float] = {}
        # Explicit endogenous load effects survive each background frame.
        self.effects: dict[str, dict[str, float]] = {}
        self.revision = 0
        self.bucket_sec = -1
        self.last_cause = "initial"

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "TrafficFrameCommitted",
            self._on_frame_committed,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("traffic.frame.commit", self._plan_commit_frame)
        registry.register_query("traffic.conditions.read", self._query_conditions)

    def initialize(self) -> None:
        geography = self.ctx.get_system("geography")
        if not geography.installed:
            return
        self.background_loads = {
            link_id: capacity * 0.12
            for link_id, capacity in geography.link_capacities().items()
        }
        self.link_loads = dict(self.background_loads)

    def link_factor(self, link_id: str) -> float:
        geography = self.ctx.get_system("geography")
        link = geography.link(link_id)
        if not link:
            return 1.0
        load = max(0.0, self.link_loads.get(link_id, 0.0))
        capacity = max(1.0, float(link["capacity_vph"]))
        utilization = load / capacity
        return 1.0 + float(link.get("bpr_alpha", 0.15)) * utilization ** float(link.get("bpr_beta", 4.0))

    def assignment_view(self, od_pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Build private candidate routes for the background assignment process."""
        geography = self.ctx.get_system("geography")
        routes: list[dict[str, Any]] = []
        for pair in od_pairs:
            origin, destination = str(pair["origin"]), str(pair["destination"])
            try:
                primary = geography.route(origin, destination, mode="car", link_factor=self.link_factor)
            except ValueError:
                continue
            candidates = [primary]
            if primary["link_path"]:
                middle = primary["link_path"][len(primary["link_path"]) // 2]
                try:
                    alternative = geography.route(
                        origin,
                        destination,
                        mode="car",
                        link_factor=self.link_factor,
                        banned_links={middle},
                    )
                except ValueError:
                    alternative = None
                if alternative and alternative["link_path"] != primary["link_path"]:
                    candidates.append(alternative)
            routes.append({
                "origin": origin,
                "destination": destination,
                "daily_trips": float(pair.get("daily_trips", 0.0)),
                "candidates": [
                    {"link_path": candidate["link_path"], "duration_min": candidate["duration_min"]}
                    for candidate in candidates
                ],
            })
        return routes

    def conditions(self, area_id: str = "") -> dict[str, Any]:
        geography = self.ctx.get_system("geography")
        if not geography.installed:
            return {"area": area_id, "congestion": 0.0, "level": "畅通", "roads": []}
        relevant: set[str] = set()
        if area_id and geography.place(area_id):
            node = geography.access_node(area_id, "car")
            relevant = set(geography.link_ids_for_node(node, mode="car"))
        if not relevant:
            relevant = set(geography.link_ids())
        by_name: dict[str, float] = {}
        for link_id in sorted(relevant):
            link = geography.link(link_id)
            utilization = self.link_loads.get(link_id, 0.0) / max(1.0, float(link["capacity_vph"]))
            by_name[link["name"]] = max(by_name.get(link["name"], 0.0), utilization)
        rows = [
            {"road_name": name, "utilization": round(value, 2), "level": self._level(value)}
            for name, value in sorted(by_name.items())
        ]
        mean = sum(row["utilization"] for row in rows) / max(1, len(rows))
        place = geography.place(area_id) if area_id else None
        city = geography.city_identity() or {"name": ""}
        display_area = place["name"] if place else city["name"]
        return {
            "area": display_area,
            "congestion": round(mean, 2),
            "level": self._level(mean),
            "roads": rows,
            "observed_at": self.ctx.clock.iso(),
            "revision": self.revision,
        }

    def _plan_commit_frame(self, command: CommandEnvelope) -> CommandPlan:
        # ``link_loads`` remains accepted for traffic-assignment callers; all
        # new producers use the explicit background component.
        raw_loads = command.payload.get("background_loads", command.payload.get("link_loads"))
        if not isinstance(raw_loads, dict):
            raise CommandRejected("invalid_traffic_frame", "background_loads must be an object")
        geography = self.ctx.get_system("geography")
        loads: dict[str, float] = {}
        for link_id, value in sorted(raw_loads.items(), key=lambda item: str(item[0])):
            if not geography.link(str(link_id)):
                raise CommandRejected("unknown_road_link", "traffic frame references an unknown link")
            try:
                loads[str(link_id)] = max(0.0, float(value))
            except (TypeError, ValueError) as exc:
                raise CommandRejected("invalid_traffic_frame", "load must be numeric") from exc
        if not loads:
            raise CommandRejected("invalid_traffic_frame", "frame cannot be empty")
        return CommandPlan(
            result={"revision": self.revision + 1, "link_count": len(loads)},
            events=(Event(
                "TrafficFrameCommitted",
                {"background_loads": loads, "link_loads": loads,
                 "bucket_sec": int(command.payload.get("bucket_sec", self.ctx.clock.seconds())),
                 "cause": str(command.payload.get("cause", "demand_assignment"))},
                command.source, CATEGORY_SYSTEM,
            ),),
            changed_refs=("traffic:city",),
        )

    def _on_frame_committed(self, event: Event) -> None:
        self.background_loads = {str(key): float(value) for key, value in event.payload.get("background_loads", event.payload["link_loads"]).items()}
        self._recompute_loads()
        self.bucket_sec = int(event.payload["bucket_sec"])
        self.last_cause = str(event.payload.get("cause", "demand_assignment"))
        self.revision += 1
        city = self.ctx.get_system("geography").city_identity() or {"city_id": ""}
        self._publish(Event(
            SystemEvents.TRAFFIC_CHANGED,
            {
                "area": city["city_id"],
                "congestion": self.conditions()["congestion"],
                "cause": self.last_cause,
            },
            source=f"system:{self.name}",
            category=CATEGORY_SYSTEM,
        ))

    def _query_conditions(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        area = str(payload.get("area", ""))
        if area:
            area = self.ctx.get_system("spatial").require_place(area, actor_ref=actor_ref)
        return self.conditions(area)

    def _recompute_loads(self) -> None:
        self.link_loads = dict(self.background_loads)
        for effect in self.effects.values():
            link_id = str(effect["link_id"])
            if link_id in self.link_loads:
                self.link_loads[link_id] = max(0.0, self.link_loads[link_id] + float(effect["delta"]))

    def snapshot(self) -> dict[str, Any]:
        return {
            "link_loads": deepcopy(self.link_loads),
            "background_loads": deepcopy(self.background_loads),
            "effects": deepcopy(self.effects),
            "revision": self.revision,
            "bucket_sec": self.bucket_sec,
            "last_cause": self.last_cause,
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.link_loads = {str(key): float(value) for key, value in state.get("link_loads", {}).items()}
        self.background_loads = {str(key): float(value) for key, value in state.get("background_loads", self.link_loads).items()}
        self.effects = deepcopy(state.get("effects", {}))
        self._recompute_loads()
        self.revision = int(state.get("revision", 0))
        self.bucket_sec = int(state.get("bucket_sec", -1))
        self.last_cause = str(state.get("last_cause", "initial"))

    @staticmethod
    def _level(utilization: float) -> str:
        if utilization < 0.55:
            return "畅通"
        if utilization < 0.85:
            return "缓行"
        if utilization < 1.15:
            return "拥堵"
        return "严重拥堵"
