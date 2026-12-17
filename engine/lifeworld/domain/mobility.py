"""Topology-backed mobility, map projection, and key-journey lifecycle."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    BusinessStateEffect,
    command_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest
from .mobility_core import MobilitySystem as CoreMobilitySystem
from .mobility_itineraries import ItineraryMixin, combine
from .journey_records import ITINERARY


class MobilitySystem(ItineraryMixin, CoreMobilitySystem):
    """Route current-world mobility through the installed GeographySystem."""

    business_records = (
        ITINERARY,
        BusinessRecordContract(
            "mobility.journey",
            "journey_id",
            (
                scalar_field("destination", "scalar.identifier"),
                scalar_field("journey_id", "scalar.identifier"),
                scalar_field("origin", "scalar.identifier"),
                scalar_field("status", "scalar.state"),
            ),
            BusinessLifecycle(
                "status",
                ("cancelled", "completed", "in_progress"),
                ("in_progress",),
                ("cancelled", "completed"),
                (
                    BusinessStateEffect(command_trigger("mobility.journey.start"), "", "in_progress", False),
                    BusinessStateEffect(command_trigger("mobility.journey.cancel"), "in_progress", "cancelled", False),
                    BusinessStateEffect(command_trigger("mobility.journey.advance"), "in_progress", "completed", False),
                ),
            ),
            (BusinessProjection(
                "mobility.journey.read",
                "journey",
                ("destination", "journey_id", "origin", "status"),
            ),),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.journeys: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        super().register()
        self.register_itineraries()
        for event_type, handler in (
            ("JourneyStarted", self._on_journey_started),
            ("JourneyAdvanced", self._on_journey_advanced),
            ("JourneyCompleted", self._on_journey_completed),
            ("JourneyCancelled", self._on_journey_cancelled),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=5
            )
        registry = self.ctx.kernel.registry
        registry.register_command("mobility.journey.start", self._plan_start_journey)
        registry.register_command(
            "mobility.journey.advance", self._plan_advance_journey
        )
        registry.register_command("mobility.journey.cancel", self._plan_cancel_journey)
        registry.register_query("mobility.journey.read", self._query_journey)
        registry.register_query("mobility.map.overview", self._query_map_overview)

    def estimate_route(
        self, origin: str, destination: str, *, mode: str = "car"
    ) -> dict[str, Any]:
        if mode == "transit":
            return self.ctx.get_system("transit").plan_route(origin, destination)
        if not self.ctx.has_system("geography"):
            raise ValueError("current mobility requires GeographySystem")
        geography = self.ctx.get_system("geography")
        if not geography.installed:
            raise ValueError("current mobility requires installed geography data")
        if not geography.place(origin) or not geography.place(destination):
            raise ValueError("origin and destination must be declared geography places")
        if mode not in self.vehicle_profiles:
            raise ValueError(f"unknown vehicle mode: {mode}")
        local_effect = (
            sum(self.effects.get(origin, {}).values())
            + sum(self.effects.get(destination, {}).values())
        ) / 2.0
        weather_factor = self._weather_factor(destination, mode)
        traffic = self.ctx.get_system("traffic")
        raw = geography.route(
            origin,
            destination,
            mode=mode,
            link_factor=lambda link_id: traffic.link_factor(link_id)
            * (1.0 + local_effect)
            * weather_factor,
        )
        duration = round(float(raw["duration_min"]), 1)
        conditions = traffic.conditions(destination)
        return {
            "origin": origin,
            "destination": destination,
            "mode": mode,
            # Dispatch contract: path entries are canonical place references.
            "path": [origin] if origin == destination else [origin, destination],
            "link_path": raw["link_path"],
            "node_path": raw["node_path"],
            "link_durations_min": raw["link_durations_min"],
            "geometry": raw["geometry"],
            "steps": raw["steps"],
            "distance_km": round(float(raw["distance_km"]), 2),
            "duration_min": duration,
            "eta_range_min": [
                max(0, round(duration * 0.9, 1)),
                round(duration * 1.18 + 1, 1),
            ],
            "destination_congestion": conditions["congestion"],
            "traffic_level": conditions["level"],
            "destination_weather": self._weather(destination),
            "forecast_generated_at": self.ctx.clock.iso(),
        }

    def present_route(self, route: dict[str, Any]) -> dict[str, Any]:
        public = deepcopy(route)
        for key in (
            "link_path",
            "node_path",
            "link_durations_min",
            "path",
            "route_id",
            "operator_ref",
        ):
            public.pop(key, None)
        spatial = self.ctx.get_system("spatial")
        for key in ("origin", "destination"):
            place = spatial.places.get(str(public.get(key, "")))
            if place:
                public[key] = place["name"]
        return public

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
        try:
            return self.present_route(
                self.estimate_route(
                    origin, destination, mode=str(payload.get("mode", "car"))
                )
            )
        except ValueError as exc:
            raise CommandRejected("route_unavailable", str(exc)) from exc

    def _query_conditions(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        area = self.ctx.get_system("spatial").require_place(
            str(payload.get("area", "")), actor_ref=actor_ref
        )
        conditions = self.ctx.get_system("traffic").conditions(area)
        return {
            **conditions,
            "weather": self._weather(area),
            "active_disruptions": len(self.effects.get(area, {})),
        }

    def _query_map_overview(self, payload, actor_ref, resource_ref, constraints):
        del payload, actor_ref, resource_ref, constraints
        geography = self.ctx.get_system("geography")
        projection = geography.map_projection()
        if not projection["city"]:
            raise CommandRejected("map_unavailable", "offline map data is unavailable")
        projection["traffic"] = self.ctx.get_system("traffic").conditions()
        return projection

    def _plan_start_journey(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        spatial = self.ctx.get_system("spatial")
        entity_ref = str(payload.get("entity_ref") or command.actor_ref).strip()
        if not entity_ref:
            raise CommandRejected("invalid_journey", "entity_ref is required")
        if (
            command.actor_ref
            and entity_ref != command.actor_ref
            and not command.source.startswith("system:")
        ):
            raise CommandRejected(
                "journey_forbidden", "a user may only start their own journey"
            )
        origin_ref = str(payload.get("origin") or spatial.location_of(entity_ref) or "")
        origin = spatial.require_place(origin_ref, actor_ref=entity_ref)
        if spatial.location_of(entity_ref) != origin:
            raise CommandRejected("location_unavailable", "actual departure place required")
        destination = spatial.require_place(
            str(payload.get("destination", payload.get("dest", ""))),
            actor_ref=entity_ref,
        )
        mode = str(payload.get("mode", "car"))
        if mode == "transit":
            raise CommandRejected(
                "navigation_mode_unsupported",
                "turn-by-turn transit navigation is not available yet",
            )
        try:
            route = self.estimate_route(origin, destination, mode=mode)
        except ValueError as exc:
            raise CommandRejected("route_unavailable", str(exc)) from exc
        journey_id = str(payload.get("journey_id") or f"journey:{command.command_id}")
        existing = self.journeys.get(journey_id)
        if existing:
            raise CommandRejected("journey_exists", "journey_id already exists")
        started_at = self.ctx.clock.seconds()
        link_durations = route.get("link_durations_min") or [
            max(1.0 / 60.0, float(route["duration_min"]))
        ]
        schedules = []
        elapsed_sec = 0
        for index, minutes in enumerate(link_durations, start=1):
            elapsed_sec += max(1, int(round(float(minutes) * 60)))
            schedules.append(
                ScheduleRequest(
                    due_sec=started_at + elapsed_sec,
                    command=CommandEnvelope(
                        "mobility.journey.advance",
                        {
                            "journey_id": journey_id,
                            "step_index": index,
                            "step_count": len(link_durations),
                        },
                        source="system:mobility",
                        aggregate_ref=journey_id,
                    ),
                    owner_system=self.name,
                    priority=40,
                    dedupe_key=f"journey-progress:{journey_id}:{index}",
                )
            )
        participation = self.ctx.get_system("resources").person_time_plan(command, entity_ref, "journey:" + journey_id, started_at, started_at + elapsed_sec)
        movement = spatial.travel_plan(command, entity_ref, origin, destination, "journey:" + journey_id)
        event_payload = {
            "step_due_seconds": [item.due_sec for item in schedules],
            "journey_id": journey_id,
            "entity_ref": entity_ref,
            "origin": origin,
            "destination": destination,
            "mode": mode,
            "started_at_sec": started_at,
            "expected_arrival_sec": started_at + elapsed_sec,
            "route": route,
        }
        return CommandPlan(
            result={
                "journey_id": journey_id,
                "status": "in_progress",
                "route": self.present_route(route),
            },
            events=(
                *participation.events, *movement.events,
                Event("JourneyStarted", event_payload, command.source, CATEGORY_SYSTEM),
            ),
            schedules=tuple(schedules),
            changed_refs=(journey_id, entity_ref, *participation.changed_refs, *movement.changed_refs),
        )

    def _plan_advance_journey(self, command: CommandEnvelope) -> CommandPlan:
        journey_id = str(command.payload.get("journey_id", ""))
        journey = self.journeys.get(journey_id)
        if not journey or journey["status"] != "in_progress":
            return CommandPlan(result={"journey_id": journey_id, "ignored": True})
        index = int(command.payload.get("step_index", 0))
        count = max(1, int(command.payload.get("step_count", 1)))
        if (count != len(journey["step_due_seconds"]) or index != journey["step_index"] + 1
            or index > count or self.ctx.clock.seconds() < journey["step_due_seconds"][index - 1]):
            return CommandPlan()
        is_final = index == count
        completion = CommandPlan()
        if is_final:
            completion = combine({}, self.ctx.get_system("spatial").arrival_plan(command, journey["entity_ref"], journey["destination"], "journey:" + journey_id),
                self.ctx.get_system("resources").release_person_time_plan(command, "journey:" + journey_id))
        event_type = "JourneyCompleted" if is_final else "JourneyAdvanced"
        event_payload = {
            "journey_id": journey_id,
            "entity_ref": journey["entity_ref"],
            "destination": journey["destination"],
            "step_index": index,
            "progress": round(min(1.0, index / count), 4),
        }
        return CommandPlan(
            result={
                "journey_id": journey_id,
                "status": "completed" if is_final else "in_progress",
            },
            events=(*completion.events, Event(event_type, event_payload, command.source, CATEGORY_SYSTEM)),
            changed_refs=(journey_id, journey["entity_ref"], *completion.changed_refs),
        )

    def _plan_cancel_journey(self, command: CommandEnvelope) -> CommandPlan:
        journey_id = str(command.payload.get("journey_id", ""))
        journey = self.journeys.get(journey_id)
        if not journey or journey["status"] != "in_progress":
            raise CommandRejected("journey_unavailable", "active journey not found")
        if (
            command.actor_ref
            and journey["entity_ref"] != command.actor_ref
            and not command.source.startswith("system:")
        ):
            raise CommandRejected(
                "journey_forbidden", "a user may only cancel their own journey"
            )
        end = combine({}, self.ctx.get_system("spatial").unconfirmed_plan(command, journey["entity_ref"], "journey:" + journey_id, "journey_cancelled"),
            self.ctx.get_system("resources").release_person_time_plan(command, "journey:" + journey_id))
        return CommandPlan(
            result={"journey_id": journey_id, "status": "cancelled"},
            events=(
                *end.events,
                Event(
                    "JourneyCancelled",
                    {
                        "journey_id": journey_id,
                        "entity_ref": journey["entity_ref"],
                        "reason": str(command.payload.get("reason", "user_cancelled")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(journey_id, *end.changed_refs),
        )

    def _on_journey_started(self, event: Event) -> None:
        self.journeys[event.payload["journey_id"]] = {
            **deepcopy(event.payload),
            "status": "in_progress",
            "progress": 0.0,
            "step_index": 0,
        }

    def _on_journey_advanced(self, event: Event) -> None:
        journey = self.journeys.get(event.payload["journey_id"])
        if journey and journey["status"] == "in_progress":
            journey["progress"] = float(event.payload["progress"])
            journey["step_index"] = event.payload["step_index"]

    def _on_journey_completed(self, event: Event) -> None:
        journey = self.journeys.get(event.payload["journey_id"])
        if not journey or journey["status"] != "in_progress":
            return
        journey["status"] = "completed"
        journey["progress"] = 1.0
        journey["completed_at_sec"] = event.at_sec
        journey["step_index"] = event.payload["step_index"]

    def _on_journey_cancelled(self, event: Event) -> None:
        journey = self.journeys.get(event.payload["journey_id"])
        if journey and journey["status"] == "in_progress":
            journey["status"] = "cancelled"
            journey["cancelled_at_sec"] = event.at_sec
            journey["cancel_reason"] = event.payload["reason"]

    def _query_journey(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        journey = deepcopy(self.journeys.get(str(payload.get("journey_id", ""))))
        if not journey or (actor_ref and journey["entity_ref"] != actor_ref):
            return {"journey": None}
        journey["route"] = self.present_route(journey["route"])
        spatial = self.ctx.get_system("spatial")
        for key in ("origin", "destination"):
            place = spatial.places.get(str(journey.get(key, "")))
            if place:
                journey[key] = place["name"]
        journey.pop("entity_ref", None)
        journey.pop("started_at_sec", None)
        journey.pop("expected_arrival_sec", None)
        journey.pop("step_due_seconds", None)
        journey.pop("step_index", None)
        return {"journey": journey}

    def snapshot(self) -> dict[str, Any]:
        state = super().snapshot()
        state["journeys"] = deepcopy(self.journeys)
        state["itineraries"] = deepcopy(self.itineraries)
        return state

    def restore(self, state: dict[str, Any]) -> None:
        super().restore(state)
        self.journeys = deepcopy(state["journeys"])
        self.itineraries = deepcopy(state["itineraries"])
        self.rebuild_itinerary_index()
