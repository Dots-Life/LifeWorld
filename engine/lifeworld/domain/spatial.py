"""Authoritative places, entity locations, POIs, and spatial lookup."""

from __future__ import annotations

import math
import re
import unicodedata
from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected


class SpatialSystem(BaseSystem):
    name = "spatial"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.places: dict[str, dict[str, Any]] = {}
        self.entity_locations: dict[str, str] = {}
        self.movements = {}
        self.uncertain_positions = {}
        self.pois: dict[str, dict[str, Any]] = {}
        self.distances: dict[str, float] = {}
        self.aliases: dict[str, set[str]] = {}
        self._poi_sequence = 0

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "SpatialPlaceRegistered",
            self._on_place_registered,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "SpatialEntityLocated",
            self._on_entity_located,
            subscriber_name=self.name,
            priority=5,
        )
        for kind in ("SpatialTravelStarted", "SpatialPositionUnconfirmed"):
            self.ctx.bus.subscribe(
                kind, self._on_travel, subscriber_name=self.name, priority=5
            )
        registry = self.ctx.kernel.registry
        registry.register_command("spatial.place.register", self._plan_register_place)
        registry.register_command("spatial.entity.locate", self._plan_locate_entity)
        registry.register_query("spatial.place.read", self._query_place)
        registry.register_query("spatial.poi.search", self._query_pois)
        registry.register_query("spatial.distance.read", self._query_distance)
        registry.register_query("location.current.read", self._query_current_location)

    def define_place(
        self,
        place_id: str,
        name: str,
        city: str = "",
        *,
        kind: str = "area",
        latitude: float | None = None,
        longitude: float | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self._remove_aliases_for(place_id)
        self.places[place_id] = {
            "place_id": place_id,
            "name": name,
            "city": city,
            "kind": kind,
            "latitude": latitude,
            "longitude": longitude,
            "attributes": deepcopy(attributes or {}),
        }
        self._register_alias(name, place_id)
        without_qualifier = re.sub(r"[（(][^）)]*[）)]", "", name).strip()
        if without_qualifier and without_qualifier != name:
            self._register_alias(without_qualifier, place_id)
        for alias in (attributes or {}).get("aliases", []):
            self._register_alias(str(alias), place_id)
        if self.ctx.has_system("networks"):
            networks = self.ctx.get_system("networks")
            if place_id not in networks.nodes:
                networks.add_node(
                    place_id, "place", {"name": name, "city": city, "kind": kind}
                )

    def locate_entity(self, entity_ref: str, place_id: str) -> None:
        if place_id not in self.places:
            raise KeyError(place_id)
        self.entity_locations[entity_ref] = place_id
        self.movements.pop(entity_ref, None)
        self.uncertain_positions.pop(entity_ref, None)

    def place(self, place_id: str) -> dict[str, Any] | None:
        """A copy of the authoritative place and its declared region attributes."""
        value = self.places.get(place_id)
        return deepcopy(value) if value is not None else None

    def location_of(self, entity_ref: str) -> str | None:
        if entity_ref in self.movements or entity_ref in self.uncertain_positions:
            return None
        return self.entity_locations.get(entity_ref)

    def resolve_place(self, reference: str, *, actor_ref: str = "") -> str | None:
        """Resolve user-facing place language to one authoritative place id.

        Exact ids always win. Natural labels, declared aliases, and a unique
        longest alias embedded in a postal address are matched after conservative
        Unicode/punctuation normalization. Home/current references are actor-relative,
        so they never create a second synthetic area with default weather or traffic.
        """

        value = str(reference).strip()
        if not value:
            return None
        if value in self.places:
            return value
        normalized = self._normalize_reference(value)
        if actor_ref and normalized in {
            "家",
            "家中",
            "家里",
            "家附近",
            "住所",
            "住处",
            "当前位置",
            "当前地点",
            "附近",
        }:
            current = self.location_of(actor_ref)
            if current in self.places:
                return current
        candidates = set(self.aliases.get(normalized, set()))
        if not candidates:
            contained = [
                (len(alias), place_ids)
                for alias, place_ids in self.aliases.items()
                if len(alias) >= 3 and alias in normalized
            ]
            if contained:
                longest = max(length for length, _ in contained)
                for length, place_ids in contained:
                    if length == longest:
                        candidates.update(place_ids)
        if len(candidates) == 1:
            return next(iter(candidates))
        if actor_ref and candidates:
            current = self.places.get(self.entity_locations.get(actor_ref, ""), {})
            city = current.get("city")
            local = {
                place_id
                for place_id in candidates
                if city and self.places.get(place_id, {}).get("city") == city
            }
            if len(local) == 1:
                return next(iter(local))
        return None

    def require_place(self, reference: str, *, actor_ref: str = "") -> str:
        place_id = self.resolve_place(reference, actor_ref=actor_ref)
        if place_id is None:
            raise CommandRejected("unknown_place", "location is unavailable")
        return place_id

    def add_poi(
        self,
        area_id: str,
        category: str,
        poi: dict[str, Any],
        *,
        poi_id: str = "",
    ) -> str:
        if area_id not in self.places:
            self.define_place(area_id, area_id)
        poi_id = poi_id or f"poi:{area_id}:{self._poi_sequence}"
        self._poi_sequence += 1
        record = {
            "poi_id": poi_id,
            "area_id": area_id,
            "category": category,
            **deepcopy(poi),
        }
        self.pois[poi_id] = record
        self.entity_locations[poi_id] = area_id
        return poi_id

    def search_pois(self, area_id: str, category: str = "") -> list[dict[str, Any]]:
        scope = {area_id}
        selected = self.places.get(area_id, {})
        if selected.get("kind") == "city":
            scope.update(
                place_id
                for place_id, place in self.places.items()
                if place.get("city") == selected.get("city")
            )
        results: list[dict[str, Any]] = []
        for record in self.pois.values():
            if record["area_id"] not in scope or (
                category and record["category"] != category
            ):
                continue
            row = deepcopy(record)
            place = self.places.get(record["area_id"], {})
            row["area_name"] = place.get("name", "")
            row.setdefault(
                "address", (place.get("attributes") or {}).get("address", "")
            )
            row["distance_km"] = round(self.distance(area_id, record["area_id"]), 3)
            results.append(row)

        # The current POI projection is the deterministic union of explicitly
        # registered POI entities and public, routable place records.
        city = str(selected.get("city", ""))
        candidates: list[dict[str, Any]] = []
        for place_id, place in self.places.items():
            if city and place.get("city") != city:
                continue
            if category and not self._place_matches_category(place, category):
                continue
            distance_km = self.distance(area_id, place_id)
            # A normal nearby search should not leak remote-city gateways. A
            # city/town-centre query is the explicit request for the full city.
            if (
                selected.get("kind") not in {"city", "town_center"}
                and distance_km > 8.0
            ):
                continue
            attributes = place.get("attributes") or {}
            candidates.append(
                {
                    "poi_id": f"place:{place_id}",
                    "area_id": place_id,
                    "category": str(place.get("kind", "place")),
                    "name": str(place.get("name", place_id)),
                    "address": str(attributes.get("address", "")),
                    "area_name": str(place.get("name", "")),
                    "distance_km": round(distance_km, 3),
                }
            )
        results.extend(candidates)
        results.sort(key=lambda row: (row["distance_km"], row["name"], row["poi_id"]))
        return results[:50]

    @classmethod
    def _place_matches_category(cls, place: dict[str, Any], category: str) -> bool:
        requested = cls._normalize_reference(category)
        aliases = {
            "hospital": {"medical", "clinic", "医院", "诊所", "医疗"},
            "park": {"park", "waterfront", "公园", "滨水"},
            "grocery": {"market", "commercial", "市场", "商场", "生鲜"},
        }
        values = {
            cls._normalize_reference(str(place.get("kind", ""))),
            cls._normalize_reference(str(place.get("name", ""))),
            *(
                cls._normalize_reference(str(alias))
                for alias in (place.get("attributes") or {}).get("aliases", [])
            ),
        }
        expanded = {requested}
        for group in aliases.values():
            normalized_group = {cls._normalize_reference(value) for value in group}
            if requested in normalized_group:
                expanded.update(normalized_group)
        return bool(values & expanded)

    def set_distance(self, origin: str, destination: str, km: float) -> None:
        if km < 0:
            raise ValueError("distance cannot be negative")
        self.distances[self._key(origin, destination)] = float(km)

    def distance(self, origin: str, destination: str) -> float:
        if origin == destination:
            return 0.0
        explicit = self.distances.get(self._key(origin, destination))
        if explicit is not None:
            return explicit
        left = self.places.get(origin, {})
        right = self.places.get(destination, {})
        if all(
            value is not None
            for value in (
                left.get("latitude"),
                left.get("longitude"),
                right.get("latitude"),
                right.get("longitude"),
            )
        ):
            return self._haversine(
                float(left["latitude"]),
                float(left["longitude"]),
                float(right["latitude"]),
                float(right["longitude"]),
            )
        raise CommandRejected(
            "distance_unavailable",
            "distance requires declared coordinates or a measured connection",
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "places": self.places,
            "entity_locations": self.entity_locations,
            "movements": self.movements,
            "uncertain_positions": self.uncertain_positions,
            "pois": self.pois,
            "distances": self.distances,
            "aliases": {key: sorted(values) for key, values in self.aliases.items()},
            "poi_sequence": self._poi_sequence,
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.places = deepcopy(state.get("places", {}))
        self.entity_locations = dict(state["entity_locations"])
        self.movements = deepcopy(state["movements"])
        self.uncertain_positions = deepcopy(state["uncertain_positions"])
        self.pois = deepcopy(state.get("pois", {}))
        self.distances = {
            str(key): float(value) for key, value in state.get("distances", {}).items()
        }
        self.aliases = {
            str(key): {str(item) for item in values}
            for key, values in state.get("aliases", {}).items()
        }
        if not self.aliases:
            for place_id, place in self.places.items():
                name = str(place.get("name", place_id))
                self._register_alias(name, place_id)
                without_qualifier = re.sub(r"[（(][^）)]*[）)]", "", name).strip()
                if without_qualifier and without_qualifier != name:
                    self._register_alias(without_qualifier, place_id)
                for alias in (place.get("attributes") or {}).get("aliases", []):
                    self._register_alias(str(alias), place_id)
        self._poi_sequence = int(state.get("poi_sequence", 0))

    def _plan_register_place(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        place_id = str(payload.get("place_id", "")).strip()
        name = str(payload.get("name", "")).strip()
        if not place_id or not name:
            raise CommandRejected("invalid_place", "place_id and name are required")
        event_payload = {
            "place_id": place_id,
            "name": name,
            "city": str(payload.get("city", "")),
            "kind": str(payload.get("kind", "area")),
            "latitude": payload.get("latitude"),
            "longitude": payload.get("longitude"),
            "attributes": dict(payload.get("attributes") or {}),
        }
        return CommandPlan(
            result={"place_id": place_id},
            events=(
                Event(
                    "SpatialPlaceRegistered",
                    event_payload,
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"place:{place_id}",),
        )

    def _plan_locate_entity(self, command: CommandEnvelope) -> CommandPlan:
        entity_ref = str(command.payload.get("entity_ref", "")).strip()
        place_id = str(command.payload.get("place_id", "")).strip()
        if entity_ref in self.movements:
            raise CommandRejected(
                "invalid_location", "actual arrival must close the active movement"
            )
        if not entity_ref or place_id not in self.places:
            raise CommandRejected(
                "invalid_location", "known place_id and entity_ref required"
            )
        return CommandPlan(
            result={"entity_ref": entity_ref, "place_id": place_id},
            events=(
                Event(
                    "SpatialEntityLocated",
                    {"entity_ref": entity_ref, "place_id": place_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(entity_ref,),
        )

    def travel_plan(self, command, entity_ref, origin, destination, travel_ref):
        if self.location_of(entity_ref) != origin or destination not in self.places:
            raise CommandRejected(
                "location_unavailable", "actual departure place required"
            )
        return CommandPlan(
            events=(
                Event(
                    "SpatialTravelStarted",
                    dict(
                        entity_ref=entity_ref,
                        origin=origin,
                        destination=destination,
                        travel_ref=travel_ref,
                        at_sec=self.ctx.clock.seconds(),
                    ),
                    "system:spatial",
                ),
            ),
            changed_refs=(entity_ref,),
        )

    def arrival_plan(self, command, entity_ref, destination, travel_ref):
        movement = self.movements.get(entity_ref)
        if (
            not movement
            or movement["travel_ref"] != travel_ref
            or movement["destination"] != destination
        ):
            raise CommandRejected(
                "location_unavailable", "arrival must match the actual movement"
            )
        return CommandPlan(
            events=(
                Event(
                    "SpatialEntityLocated",
                    dict(
                        entity_ref=entity_ref,
                        place_id=destination,
                        travel_ref=travel_ref,
                    ),
                    "system:spatial",
                ),
            ),
            changed_refs=(entity_ref,),
        )

    def unconfirmed_plan(self, command, entity_ref, travel_ref, reason):
        movement = self.movements.get(entity_ref)
        if not movement or movement["travel_ref"] != travel_ref:
            raise CommandRejected("location_unavailable", "active movement required")
        return CommandPlan(
            events=(
                Event(
                    "SpatialPositionUnconfirmed",
                    dict(
                        entity_ref=entity_ref,
                        travel_ref=travel_ref,
                        reason=reason,
                        at_sec=self.ctx.clock.seconds(),
                    ),
                    "system:spatial",
                ),
            ),
            changed_refs=(entity_ref,),
        )

    def _on_travel(self, event):
        p = event.payload
        if event.type == "SpatialTravelStarted":
            self.movements[p["entity_ref"]] = deepcopy(p)
        else:
            self.movements.pop(p["entity_ref"], None)
            self.uncertain_positions[p["entity_ref"]] = deepcopy(p)

    def _on_place_registered(self, event: Event) -> None:
        payload = event.payload
        self.define_place(
            payload["place_id"],
            payload["name"],
            payload.get("city", ""),
            kind=payload.get("kind", "area"),
            latitude=payload.get("latitude"),
            longitude=payload.get("longitude"),
            attributes=payload.get("attributes"),
        )

    def _on_entity_located(self, event: Event) -> None:
        self.locate_entity(event.payload["entity_ref"], event.payload["place_id"])

    def _query_place(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        place_id = self.require_place(
            str(payload.get("place_id", "")), actor_ref=actor_ref
        )
        place = self.places.get(place_id)
        return {"place": deepcopy(place) if place else None}

    def _query_pois(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        area_id = self.require_place(
            str(payload.get("area", payload.get("area_id", ""))),
            actor_ref=actor_ref,
        )
        category = str(payload.get("category", ""))
        results = self.search_pois(area_id, category)
        for row in results:
            row.pop("poi_id", None)
            row.pop("area_id", None)
        return {
            "area": self.places[area_id]["name"],
            "category": category,
            "results": results,
        }

    def _query_distance(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        origin = self.require_place(str(payload.get("origin", "")), actor_ref=actor_ref)
        destination = self.require_place(
            str(payload.get("destination", payload.get("dest", ""))),
            actor_ref=actor_ref,
        )
        return {
            "origin": origin,
            "destination": destination,
            "distance_km": self.distance(origin, destination),
        }

    def _query_current_location(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        place_id = self.location_of(actor_ref)
        return {
            "actor_ref": actor_ref,
            "place_id": place_id,
            "place": deepcopy(self.places.get(place_id or "")),
            "last_known_place_id": self.entity_locations.get(actor_ref),
            "movement": deepcopy(self.movements.get(actor_ref)),
            "uncertainty": deepcopy(self.uncertain_positions.get(actor_ref)),
        }

    @staticmethod
    def _key(origin: str, destination: str) -> str:
        return "|".join(sorted((origin, destination)))

    def _register_alias(self, alias: str, place_id: str) -> None:
        normalized = self._normalize_reference(alias)
        if normalized:
            self.aliases.setdefault(normalized, set()).add(place_id)

    def _remove_aliases_for(self, place_id: str) -> None:
        for key in list(self.aliases):
            self.aliases[key].discard(place_id)
            if not self.aliases[key]:
                self.aliases.pop(key)

    @staticmethod
    def _normalize_reference(value: str) -> str:
        text = unicodedata.normalize("NFKC", str(value)).strip().lower()
        return re.sub(r"[\s,，。;；:：/\\|·•_\-]+", "", text)

    @staticmethod
    def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        radius = 6371.0
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        delta_phi = math.radians(lat2 - lat1)
        delta_lambda = math.radians(lon2 - lon1)
        value = (
            math.sin(delta_phi / 2) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
        )
        return round(radius * 2 * math.atan2(math.sqrt(value), math.sqrt(1 - value)), 3)
