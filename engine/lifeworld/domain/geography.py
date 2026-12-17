"""Engine-only authority for an installed, versioned geography bundle."""

from __future__ import annotations

import heapq
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..geography import extend_with_place_anchors, validate_geography_bundle


class GeographySystem(BaseSystem):
    name = "geography"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.bundle: dict[str, Any] | None = None
        self._adjacency: dict[str, dict[str, list[tuple[str, str, bool]]]] = {}

    def register(self) -> None:
        # Deliberately no public query or command: Apps consume projections from
        # Spatial, Mobility, Traffic, and Transit instead of privileged source data.
        return None

    @property
    def installed(self) -> bool:
        return self.bundle is not None

    def install(self, bundle: dict[str, Any]) -> None:
        validate_geography_bundle(bundle)
        incoming = bundle["manifest"]["content_digest"]
        if self.bundle and self.bundle["manifest"]["content_digest"] != incoming:
            raise ValueError("a different geography bundle is already installed")
        self.bundle = deepcopy(bundle)
        self._build_indexes()
        self._project_places()

    def _project_places(self) -> None:
        if not self.bundle or not self.ctx.has_system("spatial"):
            return
        spatial = self.ctx.get_system("spatial")
        bundle_ref = self.bundle["manifest"]["bundle_id"]
        city = self.bundle["manifest"]["city_name"]
        for place_id, place in self.bundle["places"].items():
            # An earlier explicit Spatial declaration is a task/owner override.
            # Geography supplies the baseline but must not silently erase its
            # district, access, or accessibility attributes.
            if place_id in spatial.places:
                continue
            attributes = deepcopy(place)
            attributes.pop("name", None)
            attributes.pop("kind", None)
            attributes.pop("lat", None)
            attributes.pop("lon", None)
            spatial.define_place(
                place_id,
                place["name"],
                city,
                kind=place["kind"],
                latitude=float(place["lat"]),
                longitude=float(place["lon"]),
                attributes={
                    **attributes,
                    "geography_bundle_ref": bundle_ref,
                },
            )

    def compile_place_anchors(
        self, spatial_places: dict[str, dict[str, Any]] | None = None
    ) -> tuple[str, ...]:
        """Compile opted-in World Data places before the build is frozen."""

        if not self.bundle:
            return ()
        world_data = self.ctx.get_system("world_data")
        if world_data.build_manifest.get("status") == "frozen":
            raise RuntimeError(
                "geography cannot be rebuilt after the world build is frozen"
            )
        places = spatial_places or self.ctx.get_system("spatial").places
        extended, added = extend_with_place_anchors(
            self.bundle, places, profile=self.model_parameters
        )
        if not added:
            return ()
        self.bundle = extended
        self._build_indexes()

        spatial = self.ctx.get_system("spatial")
        bundle_ref = self.bundle["manifest"]["bundle_id"]
        for place_id in added:
            compiled = self.bundle["places"][place_id]
            source = spatial.places[place_id]
            attributes = deepcopy(source.get("attributes") or {})
            attributes.update(
                {
                    "district": compiled["district"],
                    "address": compiled["address"],
                    "access_nodes": deepcopy(compiled["access_nodes"]),
                    "aliases": list(compiled.get("aliases") or []),
                    "geography_bundle_ref": bundle_ref,
                }
            )
            spatial.define_place(
                place_id,
                compiled["name"],
                str(source.get("city", "")),
                kind=compiled["kind"],
                latitude=float(compiled["lat"]),
                longitude=float(compiled["lon"]),
                attributes=attributes,
            )
        return added

    def city_identity(self) -> dict[str, str] | None:
        if not self.bundle:
            return None
        manifest = self.bundle["manifest"]
        return {"city_id": str(manifest["city_id"]), "name": str(manifest["city_name"])}

    def link_ids(self) -> tuple[str, ...]:
        return tuple(self.bundle["links"]) if self.bundle else ()

    def link_capacities(self) -> dict[str, float]:
        if not self.bundle:
            return {}
        return {
            link_id: float(link["capacity_vph"])
            for link_id, link in self.bundle["links"].items()
        }

    def node_coordinate(self, node_id: str) -> list[float]:
        if not self.bundle or node_id not in self.bundle["nodes"]:
            raise ValueError(f"unknown geography node: {node_id}")
        node = self.bundle["nodes"][node_id]
        return [float(node["lat"]), float(node["lon"])]

    def artifact_lock(self) -> dict[str, Any] | None:
        if not self.bundle:
            return None
        manifest = self.bundle["manifest"]
        return {
            "artifact_id": manifest["bundle_id"],
            "kind": manifest["kind"],
            "schema_id": manifest["schema_id"],
            "content_digest": manifest["content_digest"],
            "compiler_version": manifest["compiler_version"],
            "mode": manifest["mode"],
            "city_id": manifest["city_id"],
        }

    def place(self, place_id: str) -> dict[str, Any] | None:
        if not self.bundle:
            return None
        value = self.bundle["places"].get(place_id)
        return deepcopy(value) if value else None

    def place_ids(self) -> tuple[str, ...]:
        return tuple(self.bundle["places"]) if self.bundle else ()

    def access_node(self, place_id: str, mode: str) -> str:
        place = self.place(place_id)
        if not place:
            raise ValueError(f"unknown geography place: {place_id}")
        access = place["access_nodes"]
        node_id = access.get(mode) or access.get("walk")
        if not node_id:
            raise ValueError(f"place {place_id!r} is inaccessible by {mode}")
        return str(node_id)

    def route(
        self,
        origin_place: str,
        destination_place: str,
        *,
        mode: str,
        link_factor: Callable[[str], float] | None = None,
        banned_links: set[str] | None = None,
    ) -> dict[str, Any]:
        start = self.access_node(origin_place, mode)
        end = self.access_node(destination_place, mode)
        result = self.route_nodes(
            start,
            end,
            mode=mode,
            link_factor=link_factor,
            banned_links=banned_links,
        )
        return {"origin": origin_place, "destination": destination_place, **result}

    def route_nodes(
        self,
        start: str,
        end: str,
        *,
        mode: str,
        link_factor: Callable[[str], float] | None = None,
        banned_links: set[str] | None = None,
    ) -> dict[str, Any]:
        if not self.bundle:
            raise ValueError("no geography bundle is installed")
        if mode not in self.model_parameters["mode_speeds_kph"]:
            raise ValueError(f"unsupported geography mode: {mode}")
        if start == end:
            node = self.bundle["nodes"][start]
            return {
                "node_path": [start],
                "link_path": [],
                "link_durations_min": [],
                "distance_km": 0.0,
                "duration_min": 0.0,
                "geometry": [[node["lat"], node["lon"]]],
                "steps": [],
            }

        factor = link_factor or (lambda _link_id: 1.0)
        blocked = banned_links or set()
        durations = {start: 0.0}
        previous: dict[str, tuple[str, str, bool, float]] = {}
        queue: list[tuple[float, str]] = [(0.0, start)]
        while queue:
            current_cost, node_id = heapq.heappop(queue)
            if current_cost != durations.get(node_id):
                continue
            if node_id == end:
                break
            for neighbor, link_id, forward in self._adjacency.get(mode, {}).get(
                node_id, []
            ):
                if link_id in blocked:
                    continue
                minutes = self.link_base_minutes(link_id, mode) * max(
                    0.05, float(factor(link_id))
                )
                candidate = current_cost + minutes
                if candidate < durations.get(neighbor, float("inf")):
                    durations[neighbor] = candidate
                    previous[neighbor] = (node_id, link_id, forward, minutes)
                    heapq.heappush(queue, (candidate, neighbor))
        if end not in durations:
            raise ValueError(f"no {mode} route between the requested places")

        legs: list[tuple[str, str, str, bool, float]] = []
        cursor = end
        while cursor != start:
            prior, link_id, forward, minutes = previous[cursor]
            legs.append((prior, cursor, link_id, forward, minutes))
            cursor = prior
        legs.reverse()
        link_path = [leg[2] for leg in legs]
        node_path = [start] + [leg[1] for leg in legs]
        distance_km = sum(
            float(self.bundle["links"][link_id]["length_km"]) for link_id in link_path
        )
        geometry: list[list[float]] = []
        steps: list[dict[str, Any]] = []
        for _left, _right, link_id, forward, minutes in legs:
            link = self.bundle["links"][link_id]
            segment = deepcopy(link.get("geometry") or [])
            if not forward:
                segment.reverse()
            if geometry and segment:
                segment = segment[1:]
            geometry.extend(segment)
            step = {
                "instruction": f"沿{link['name']}行驶",
                "road_name": link["name"],
                "distance_km": round(float(link["length_km"]), 2),
                "duration_min": round(minutes, 1),
            }
            if steps and steps[-1]["road_name"] == step["road_name"]:
                steps[-1]["distance_km"] = round(
                    steps[-1]["distance_km"] + step["distance_km"], 2
                )
                steps[-1]["duration_min"] = round(
                    steps[-1]["duration_min"] + step["duration_min"], 1
                )
            else:
                steps.append(step)
        return {
            "node_path": node_path,
            "link_path": link_path,
            "link_durations_min": [round(leg[4], 4) for leg in legs],
            "distance_km": round(distance_km, 3),
            "duration_min": round(durations[end], 3),
            "geometry": geometry,
            "steps": steps,
        }

    def link_base_minutes(self, link_id: str, mode: str) -> float:
        if not self.bundle:
            raise ValueError("no geography bundle is installed")
        link = self.bundle["links"][link_id]
        speed = min(
            self.model_parameters["mode_speeds_kph"][mode],
            float(link["free_speed_kph"]),
        )
        signal = (
            float(link.get("signal_delay_min", 0.0)) if mode in {"car", "van"} else 0.0
        )
        return float(link["length_km"]) / max(1.0, speed) * 60.0 + signal

    def map_projection(self) -> dict[str, Any]:
        if not self.bundle:
            return {"city": None, "roads": [], "waterways": [], "bounds": None}
        manifest = self.bundle["manifest"]
        roads = [
            {
                "name": link["name"],
                "road_class": link["road_class"],
                "geometry": deepcopy(link["geometry"]),
            }
            for link in self.bundle["links"].values()
            if link.get("map_visible", True)
        ]
        visible_places = [
            {
                "name": place["name"],
                "kind": place["kind"],
                "district": place["district"],
                "coordinate": [place["lat"], place["lon"]],
            }
            for place in self.bundle["places"].values()
            if place["kind"] not in {"city", "remote"}
        ]
        transit_stops = [
            {
                "name": stop["name"],
                "coordinate": [
                    self.bundle["nodes"][stop["node_id"]]["lat"],
                    self.bundle["nodes"][stop["node_id"]]["lon"],
                ],
            }
            for stop in self.bundle.get("transit", {}).get("stops", {}).values()
        ]
        return {
            "city": {"name": manifest["city_name"], "city_id": manifest["city_id"]},
            "bounds": deepcopy(self.bundle["map"]["bounds"]),
            "districts": list(self.bundle["map"].get("districts", [])),
            "waterways": deepcopy(self.bundle["map"].get("waterways", [])),
            "buildings": deepcopy(self.bundle["map"].get("buildings", [])),
            "roads": roads,
            "places": visible_places,
            "transit_stops": transit_stops,
        }

    def transit_data(self) -> dict[str, Any]:
        return (
            deepcopy(self.bundle.get("transit", {}))
            if self.bundle
            else {"stops": {}, "routes": {}}
        )

    def demand_data(self) -> dict[str, Any]:
        return (
            deepcopy(self.bundle.get("demand", {}))
            if self.bundle
            else {"od_pairs": [], "hour_factors": []}
        )

    def link(self, link_id: str) -> dict[str, Any] | None:
        if not self.bundle:
            return None
        value = self.bundle["links"].get(link_id)
        return deepcopy(value) if value else None

    def link_ids_for_node(self, node_id: str, *, mode: str = "car") -> tuple[str, ...]:
        return tuple(
            link_id
            for _neighbor, link_id, _forward in self._adjacency.get(mode, {}).get(
                node_id, ()
            )
        )

    def snapshot(self) -> dict[str, Any]:
        return {"bundle": deepcopy(self.bundle)}

    def restore(self, state: dict[str, Any]) -> None:
        bundle = state.get("bundle")
        self.bundle = None
        self._adjacency = {}
        if bundle:
            self.install(bundle)

    def _build_indexes(self) -> None:
        self._adjacency = {
            mode: {} for mode in self.model_parameters["mode_speeds_kph"]
        }
        if not self.bundle:
            return
        for link_id, link in self.bundle["links"].items():
            left, right = link["from_node"], link["to_node"]
            for mode in link["modes"]:
                self._adjacency[mode].setdefault(left, []).append(
                    (right, link_id, True)
                )
                if link["bidirectional"]:
                    self._adjacency[mode].setdefault(right, []).append(
                        (left, link_id, False)
                    )
