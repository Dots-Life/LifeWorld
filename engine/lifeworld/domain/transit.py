"""Timetable-driven public transport over the installed geography bundle."""

from __future__ import annotations

import math
from copy import deepcopy
from datetime import timedelta
from typing import Any

from ..core.base_system import BaseSystem
from ..kernel import CommandRejected


from .transit_trips import TransitTripMixin
from .journey_records import TRIP, TICKET


class TransitSystem(TransitTripMixin, BaseSystem):
    name = "transit"
    business_records = (TRIP, TICKET)

    def __init__(self, ctx):
        super().__init__(ctx)
        self.route_delay_min: dict[str, float] = {}
        self.alerts: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.register_trips()
        registry = self.ctx.kernel.registry
        registry.register_query("transit.departures.read", self._query_departures)
        registry.register_query("transit.route.plan", self._query_route)

    def plan_route(self, origin: str, destination: str, *, depart_sec: int | None = None) -> dict[str, Any]:
        geography = self.ctx.get_system("geography")
        data = geography.transit_data()
        now_sec = self.ctx.clock.seconds() if depart_sec is None else int(depart_sec)
        origin_node = geography.access_node(origin, "walk")
        destination_node = geography.access_node(destination, "walk")
        itineraries: list[dict[str, Any]] = []
        for route_id, route in data["routes"].items():
            stop_ids = route["stop_ids"]
            for board_index, board_id in enumerate(stop_ids):
                for alight_index, alight_id in enumerate(stop_ids):
                    if board_index == alight_index:
                        continue
                    board = data["stops"][board_id]
                    alight = data["stops"][alight_id]
                    try:
                        access = geography.route_nodes(origin_node, board["node_id"], mode="walk")
                        egress = geography.route_nodes(alight["node_id"], destination_node, mode="walk")
                    except ValueError:
                        continue
                    low, high = sorted((board_index, alight_index))
                    ride_min = sum(float(value) for value in route["segment_minutes"][low:high])
                    service = route["service"]
                    forward = alight_index > board_index
                    offset_min = sum(float(value) for value in (
                        route["segment_minutes"][:board_index]
                        if forward else route["segment_minutes"][board_index:]
                    ))
                    stop_service = {**service, "start_sec": int(service["start_sec"] + offset_min * 60), "end_sec": int(service["end_sec"] + offset_min * 60)}
                    stop_arrival_sec = now_sec + int(round(access["duration_min"] * 60))
                    departure_sec = self._next_departure(stop_arrival_sec, stop_service)
                    delay_min = max(0.0, self.route_delay_min.get(route_id, 0.0))
                    departure_sec += int(round(delay_min * 60))
                    wait_min = max(0.0, (departure_sec - stop_arrival_sec) / 60.0)
                    total_min = access["duration_min"] + wait_min + ride_min + egress["duration_min"]
                    transit_stop_ids = stop_ids[low:high + 1]
                    if not forward:
                        transit_stop_ids = list(reversed(transit_stop_ids))
                    transit_geometry = [
                        geography.node_coordinate(data["stops"][stop_id]["node_id"])
                        for stop_id in transit_stop_ids
                    ]
                    itineraries.append({
                        "route_id": route_id,
                        "line_name": route["name"],
                        "transit_mode": route["mode"],
                        "operator_ref": route["operator_ref"],
                        "board_stop": board["name"],
                        "alight_stop": alight["name"],
                        "departure_at": self.ctx.clock.iso_at(departure_sec),
                        "arrival_at": self.ctx.clock.iso_at(departure_sec + int(round((ride_min + egress["duration_min"]) * 60))),
                        "walk_min": round(access["duration_min"] + egress["duration_min"], 1),
                        "wait_min": round(wait_min, 1),
                        "ride_min": round(ride_min, 1),
                        "duration_min": round(total_min, 1),
                        "fare": deepcopy(route["fare"]),
                        "steps": [
                            {"kind": "walk", "instruction": f"步行至{board['name']}", "duration_min": round(access["duration_min"], 1)},
                            {"kind": route["mode"], "instruction": f"乘坐{route['name']}至{alight['name']}", "duration_min": round(ride_min, 1)},
                            {"kind": "walk", "instruction": "步行至目的地", "duration_min": round(egress["duration_min"], 1)},
                        ],
                        "geometry": access["geometry"] + transit_geometry[1:] + egress["geometry"][1:],
                    })
        if not itineraries:
            raise ValueError("no public transit itinerary is available")
        best = min(itineraries, key=lambda value: (value["duration_min"], value["walk_min"], value["line_name"]))
        return {
            "origin": origin,
            "destination": destination,
            "mode": "transit",
            "distance_km": None,
            **best,
            "alternatives": len(itineraries),
            "forecast_generated_at": self.ctx.clock.iso(),
        }

    def departures(self, place_id: str, *, limit: int = 6) -> dict[str, Any]:
        geography = self.ctx.get_system("geography")
        data = geography.transit_data()
        start = geography.access_node(place_id, "walk")
        nearby: list[tuple[float, str, dict[str, Any]]] = []
        for stop_id, stop in data["stops"].items():
            route = geography.route_nodes(start, stop["node_id"], mode="walk")
            nearby.append((route["duration_min"], stop_id, stop))
        rows = []
        now = self.ctx.clock.seconds()
        for walk_min, stop_id, stop in sorted(nearby)[:3]:
            for route_id, route in data["routes"].items():
                if stop_id not in route["stop_ids"]:
                    continue
                stop_index = route["stop_ids"].index(stop_id)
                offset_min = sum(float(value) for value in route["segment_minutes"][:stop_index])
                stop_service = {**route["service"], "start_sec": int(route["service"]["start_sec"] + offset_min * 60), "end_sec": int(route["service"]["end_sec"] + offset_min * 60)}
                departure = self._next_departure(now + int(round(walk_min * 60)), stop_service)
                departure += int(round(max(0.0, self.route_delay_min.get(route_id, 0.0)) * 60))
                rows.append({
                    "stop_name": stop["name"],
                    "line_name": route["name"],
                    "mode": route["mode"],
                    "walk_min": round(walk_min, 1),
                    "departure_at": self.ctx.clock.iso_at(departure),
                    "minutes_until": max(0, math.ceil((departure - now) / 60)),
                    "status": "正常运营" if route_id not in self.alerts else "运营调整",
                })
        rows.sort(key=lambda row: (row["departure_at"], row["line_name"]))
        return {"place": geography.place(place_id)["name"], "departures": rows[: max(1, int(limit))], "observed_at": self.ctx.clock.iso()}

    def _next_departure(self, absolute_sec: int, service: dict[str, Any]) -> int:
        moment = self.ctx.clock.at(absolute_sec)
        midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        day_start = self.ctx.clock.sec_of(midnight)
        start = day_start + int(service["start_sec"])
        end = day_start + int(service["end_sec"])
        headway = int(service["headway_sec"])
        if absolute_sec <= start:
            return start
        candidate = start + math.ceil((absolute_sec - start) / headway) * headway
        if candidate <= end:
            return candidate
        # A headway slot beyond closing is the next local service day.
        return self.ctx.clock.sec_of(midnight + timedelta(days=1, seconds=int(service["start_sec"])))

    def _query_departures(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        place_id = self.ctx.get_system("spatial").require_place(
            str(payload.get("place_id", payload.get("area", ""))), actor_ref=actor_ref
        )
        return self.departures(place_id, limit=int(payload.get("limit", 6)))

    def _query_route(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        spatial = self.ctx.get_system("spatial")
        origin = spatial.require_place(str(payload.get("origin", "")), actor_ref=actor_ref)
        destination = spatial.require_place(str(payload.get("destination", payload.get("dest", ""))), actor_ref=actor_ref)
        try:
            return self.plan_route(origin, destination)
        except ValueError as exc:
            raise CommandRejected("transit_unavailable", str(exc)) from exc

    def snapshot(self) -> dict[str, Any]:
        return {"route_delay_min": deepcopy(self.route_delay_min), "alerts": deepcopy(self.alerts), "trips": deepcopy(self.trips), "tickets": deepcopy(self.tickets)}

    def restore(self, state: dict[str, Any]) -> None:
        self.route_delay_min = {str(key): float(value) for key, value in state.get("route_delay_min", {}).items()}
        self.alerts = deepcopy(state["alerts"])
        self.trips = deepcopy(state["trips"])
        self.tickets = deepcopy(state["tickets"])
