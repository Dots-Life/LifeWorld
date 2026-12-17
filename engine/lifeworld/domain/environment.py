"""Authoritative environmental conditions and weather observations."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.events import CATEGORY_SYSTEM, Event, WorldEvents


class EnvironmentSystem(BaseSystem):
    name = "environment"
    business_records = (
        BusinessRecordContract(
            "environment.observation",
            "area_id",
            (
                scalar_field("area_id", "scalar.identifier"),
                scalar_field("weather", "scalar.text"),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "weather.observation.read", "$", ("area_id", "weather")
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.conditions: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            WorldEvents.WEATHER_CHANGED,
            self._on_weather,
            subscriber_name=self.name,
            priority=1,
        )
        # A hazard the simulation is actively driving is weather. Without this
        # the storm moved road capacity and the care roster while the weather
        # service still reported "clear", so nothing the agent could read
        # explained why dispatch was refused or when it might reopen.
        self.ctx.bus.subscribe(
            WorldEvents.HAZARD_OBSERVATION_RECORDED,
            self._on_hazard_observation,
            subscriber_name=self.name,
            priority=1,
        )
        self.ctx.bus.subscribe(
            WorldEvents.AIR_QUALITY_CHANGED,
            self._on_air_quality,
            subscriber_name=self.name,
            priority=1,
        )
        self.ctx.bus.subscribe(
            WorldEvents.SEASON_CHANGED,
            self._on_season,
            subscriber_name=self.name,
            priority=1,
        )
        self.ctx.kernel.registry.register_query(
            "weather.observation.read", self._query_weather
        )

    def define_area(self, area_id: str, weather: str = "unknown") -> None:
        self.conditions.setdefault(
            area_id,
            {
                "area_id": area_id,
                "weather": weather,
                "temperature_c": None,
                "aqi": None,
                "pm25": None,
                "season": None,
                "updated_at": self.ctx.clock.iso(),
                "source": "local weather service",
                "severity": "",
                "duration_sec": 0,
                "confidence": 0.0,
                "public": False,
                "impact_scope": "local",
                "admin_level": "local",
                "impact_area_count": 1,
            },
        )

    def get(self, area_id: str) -> dict[str, Any]:
        if area_id not in self.conditions:
            spatial = (
                self.ctx.get_system("spatial")
                if self.ctx.has_system("spatial")
                else None
            )
            if spatial is not None and area_id not in spatial.places:
                raise KeyError(area_id)
            from ..kernel import CommandRejected

            raise CommandRejected(
                "weather_observation_unavailable",
                "no weather observation has been published for this place",
            )
        return deepcopy(self.conditions[area_id])

    def weather(self, area_id: str) -> str:
        return str(self.get(area_id).get("weather", "clear"))

    def _on_weather(self, event: Event) -> None:
        area_id = str(event.payload.get("area", ""))
        if not area_id:
            return
        self.define_area(area_id)
        previous = self.conditions[area_id]["weather"]
        condition = str(event.payload.get("condition", "clear"))
        self.conditions[area_id].update(
            {
                "weather": condition,
                "temperature_c": event.payload.get(
                    "temp_c", self.conditions[area_id]["temperature_c"]
                ),
                "updated_at": self.ctx.clock.iso(),
                "source": str(event.payload.get("source", "local weather service")),
                "severity": str(event.payload.get("severity", "")),
                "duration_sec": int(event.payload.get("duration_sec", 0)),
                "confidence": float(event.payload.get("confidence", 0.0)),
                "public": bool(event.payload.get("public", False)),
                "impact_scope": str(event.payload.get("impact_scope", "local")),
                "admin_level": str(event.payload.get("admin_level", "local")),
                "impact_area_count": int(event.payload.get("impact_area_count", 1)),
            }
        )
        self._publish(
            Event(
                "EnvironmentConditionChanged",
                {
                    "area": area_id,
                    "previous": previous,
                    "condition": condition,
                    "dimension": "weather",
                    "temperature_c": self.conditions[area_id]["temperature_c"],
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )

    def _hazard_condition(self, rainfall: float, wind: float) -> str:
        model = self.model_parameters
        for row in model["hazard_conditions"]:
            if rainfall >= row["rainfall"] or wind >= row["wind"]:
                return row["condition"]
        return model["calm_condition"]

    def _on_hazard_observation(self, event: Event) -> None:
        """Publish an active hazard as the area's current weather.

        The observation says what is happening now, not what is scheduled next:
        the agent still has to watch the storm weaken rather than read a
        recovery time off a forecast the world never published.
        """
        # Hazards name areas as "area:<place>"; weather observations are keyed by
        # the bare place id the spatial system resolves to. Storing the prefixed
        # form would file the storm under an area nobody can look up.
        reference = str(event.payload["area"])
        area_id = reference.removeprefix("area:")
        if not self.ctx.has_system("spatial"):
            areas = [area_id]
        else:
            spatial = self.ctx.get_system("spatial")
            areas = set()
            geography = (
                self.ctx.get_system("geography")
                if self.ctx.has_system("geography")
                else None
            )
            city = geography.city_identity() if geography else None
            for place_id, place in spatial.places.items():
                refs = {place_id, "area:" + place_id, place.get("city", "")}
                if self.ctx.has_system("simulation"):
                    refs.update(
                        self.ctx.get_system("simulation").regional_areas_for_place(
                            place_id
                        )
                    )
                if (
                    city
                    and area_id == city["city_id"]
                    and place.get("city") in {city["city_id"], city["name"]}
                ):
                    refs.add(reference)
                if reference in refs or area_id in refs:
                    areas.add(place_id)
            if not areas:
                raise ValueError(
                    f"hazard area has no declared spatial coverage: {reference}"
                )
        for area_id in sorted(areas):
            self._apply_hazard_weather(area_id, event)

    def _apply_hazard_weather(self, area_id, event):
        rainfall = float(event.payload["rainfall_mm_per_hour"])
        wind = float(event.payload["wind_speed_mps"])
        condition = self._hazard_condition(rainfall, wind)
        self.define_area(area_id)
        previous = self.conditions[area_id]["weather"]
        self.conditions[area_id].update(
            {
                "weather": condition,
                "updated_at": self.ctx.clock.iso(),
                "source": str(event.payload.get("source_ref", "hazard observation")),
                "hazard_kind": str(event.payload["hazard_kind"]),
                "rainfall_mm_per_hour": rainfall,
                "wind_speed_mps": wind,
                "observed_at": str(event.payload["observed_at"]),
            }
        )
        if condition == previous:
            return
        self._publish(
            Event(
                "EnvironmentConditionChanged",
                {
                    "area": area_id,
                    "previous": previous,
                    "condition": condition,
                    "dimension": "weather",
                    "temperature_c": self.conditions[area_id]["temperature_c"],
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )

    def _on_air_quality(self, event: Event) -> None:
        area_id = str(event.payload["area"])
        self.define_area(area_id)
        previous = self.conditions[area_id].get("aqi")
        self.conditions[area_id].update(
            {
                "aqi": int(event.payload["aqi"]),
                "pm25": event.payload.get("pm25"),
                "updated_at": self.ctx.clock.iso(),
                "source": str(event.payload.get("source", "local air service")),
            }
        )
        self._publish(
            Event(
                "EnvironmentConditionChanged",
                {
                    "area": area_id,
                    "previous": "" if previous is None else str(previous),
                    "condition": "air_quality",
                    "dimension": "air_quality",
                    "aqi": int(event.payload["aqi"]),
                    "pm25": event.payload.get("pm25"),
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )

    def _on_season(self, event: Event) -> None:
        area_id = str(event.payload["area"])
        self.define_area(area_id)
        previous = self.conditions[area_id].get("season")
        season = str(event.payload["season"])
        self.conditions[area_id].update(
            {
                "season": season,
                "updated_at": self.ctx.clock.iso(),
            }
        )
        self._publish(
            Event(
                "EnvironmentConditionChanged",
                {
                    "area": area_id,
                    "previous": "" if previous is None else str(previous),
                    "condition": f"season:{season}",
                    "dimension": "season",
                    "season": season,
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )

    def _query_weather(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        reference = str(payload.get("area", payload.get("area_id", "")))
        if not self.ctx.has_system("spatial"):
            area_id = reference
            area_name = reference
        else:
            spatial = self.ctx.get_system("spatial")
            area_id = spatial.require_place(reference, actor_ref=actor_ref)
            area_name = str(spatial.places.get(area_id, {}).get("name", area_id))
        return {**self.get(area_id), "area": area_name}

    def snapshot(self) -> dict[str, Any]:
        return {"conditions": self.conditions}

    def restore(self, state: dict[str, Any]) -> None:
        self.conditions = deepcopy(state.get("conditions", {}))
