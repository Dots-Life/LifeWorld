"""Time-aware information sources and published observations."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event, WorldEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class InformationSystem(BaseSystem):
    name = "information"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.sources: dict[str, dict[str, Any]] = {}
        self.observations: dict[str, dict[str, Any]] = {}
        self.public_observations: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "InformationSourceRegistered",
            self._on_source,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "InformationObservationPublished",
            self._on_observation,
            subscriber_name=self.name,
            priority=5,
        )
        for event_type in (
            WorldEvents.TRAFFIC_ACCIDENT_REPORTED,
            WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED,
            WorldEvents.POLICY_PUBLICATION_OBSERVED,
        ):
            self.ctx.bus.subscribe(event_type, self._on_public_observation,
                                   subscriber_name=self.name, priority=5)
        registry = self.ctx.kernel.registry
        registry.register_command("information.source.register", self._plan_source)
        registry.register_command(
            "information.observation.publish", self._plan_publish
        )
        registry.register_command(
            "information.observation.release", self._plan_release
        )
        registry.register_query("information.source.read", self._query_source)
        registry.register_query("information.observation.read", self._query_read)
        registry.register_query("information.search", self._query_search)
        registry.register_query("information.public.search", self._query_public_search)

    def add_source(
        self,
        source_id: str,
        name: str,
        kind: str,
        *,
        authority: float = 0.5,
        scope: list[str] | None = None,
    ) -> None:
        self.sources[source_id] = {
            "source_id": source_id,
            "name": name,
            "kind": kind,
            "authority": max(0.0, min(1.0, float(authority))),
            "scope": list(scope or []),
            "active": True,
        }

    def add_observation(
        self,
        observation_id: str,
        source_ref: str,
        topic: str,
        payload: dict[str, Any],
        *,
        area: str = "",
        valid_until_sec: int | None = None,
    ) -> None:
        if source_ref not in self.sources:
            raise KeyError(source_ref)
        self.observations[observation_id] = {
            "observation_id": observation_id,
            "source_ref": source_ref,
            "topic": topic,
            "payload": deepcopy(payload),
            "area": area,
            "published_at": self.ctx.clock.iso(),
            "published_sec": self.ctx.clock.seconds(),
            "valid_until_sec": valid_until_sec,
        }

    def _plan_source(self, command):
        payload = command.payload
        if not str(payload.get("source_id", "")).strip() or not str(
            payload.get("name", "")
        ).strip():
            raise CommandRejected("invalid_information_source", "source identity required")
        return CommandPlan(
            {"source_id": payload["source_id"]},
            (
                Event(
                    "InformationSourceRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"information-source:{payload['source_id']}",),
        )

    def _observation_event(self, command, payload):
        observation_id = str(
            payload.get("observation_id") or f"info-{command.command_id[:12]}"
        )
        source_ref = str(payload.get("source_ref", ""))
        if source_ref not in self.sources or not str(payload.get("topic", "")).strip():
            raise CommandRejected(
                "invalid_observation", "known source and topic are required"
            )
        value = {
            **dict(payload),
            "observation_id": observation_id,
            "source_ref": source_ref,
        }
        return observation_id, Event(
            "InformationObservationPublished",
            value,
            command.source,
            CATEGORY_SYSTEM,
        )

    def _plan_publish(self, command):
        payload = command.payload
        release_sec = int(payload.get("visible_after_sec", self.ctx.clock.seconds()))
        observation_id = str(
            payload.get("observation_id") or f"info-{command.command_id[:12]}"
        )
        if release_sec > self.ctx.clock.seconds():
            release_payload = dict(payload)
            release_payload["observation_id"] = observation_id
            release_payload.pop("visible_after_sec", None)
            return CommandPlan(
                {"observation_id": observation_id, "status": "scheduled"},
                schedules=(
                    ScheduleRequest(
                        release_sec,
                        CommandEnvelope(
                            "information.observation.release",
                            release_payload,
                            source="system:information",
                            aggregate_ref=f"information:{observation_id}",
                        ),
                        self.name,
                        priority=40,
                        dedupe_key=f"information-release:{observation_id}",
                    ),
                ),
                changed_refs=(f"information:{observation_id}",),
            )
        return self._plan_release(command)

    def _plan_release(self, command):
        observation_id, event = self._observation_event(command, command.payload)
        return CommandPlan(
            {"observation_id": observation_id, "status": "published"},
            (event,),
            changed_refs=(f"information:{observation_id}",),
        )

    def _on_source(self, event):
        payload = event.payload
        self.add_source(
            str(payload["source_id"]),
            str(payload["name"]),
            str(payload.get("kind", "publisher")),
            authority=float(payload.get("authority", 0.5)),
            scope=list(payload.get("scope") or []),
        )

    def _on_observation(self, event):
        payload = event.payload
        self.add_observation(
            str(payload["observation_id"]),
            str(payload["source_ref"]),
            str(payload["topic"]),
            dict(payload.get("payload") or {}),
            area=str(payload.get("area", "")),
            valid_until_sec=(
                int(payload["valid_until_sec"])
                if payload.get("valid_until_sec") is not None
                else None
            ),
        )

    def _on_public_observation(self, event):
        """Retain published information without inventing policy or prices."""
        fields, identity, topic = {
            WorldEvents.TRAFFIC_ACCIDENT_REPORTED: (
                ("area", "report_ref", "reported_at", "severity", "location_ref",
                 "lane_blockage_ratio", "vehicles_involved", "injuries_reported"),
                "report_ref", "道路交通情况通报",
            ),
            WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED: (
                ("area", "observation_ref", "disruption_ref", "reported_at",
                 "progress_ratio", "milestone", "crew_ref", "note"),
                "observation_ref", "道路设施维修进展",
            ),
            WorldEvents.POLICY_PUBLICATION_OBSERVED: (
                ("jurisdiction", "publication_ref", "policy_kind", "title", "published_at",
                 "publisher", "content_ref", "announced_effective_from"),
                "publication_ref", "公共政策公告",
            ),
        }[event.type]
        payload = event.payload
        observation_id = str(payload[identity])
        # A distinct owner-held public read model cannot be populated by the
        # internal information.observation.publish command or private records.
        self.public_observations[observation_id] = {
            "observation_id": observation_id,
            "source_ref": str(payload["source_ref"]),
            "source_name": str(payload.get("source") or topic),
            "topic": str(payload.get("title") or topic),
            "payload": {field: deepcopy(payload[field]) for field in fields if field in payload},
            "area": str(payload.get("area") or payload.get("jurisdiction") or "").removeprefix("area:"),
            "published_at": self.ctx.clock.iso(),
        }

    def _query_public_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        topic = str(payload.get("topic", "")).lower()
        area = str(payload.get("area", "")).removeprefix("area:")
        rows = [deepcopy(row) for row in self.public_observations.values()
                if (not topic or topic in row["topic"].lower())
                and (not area or row["area"] in {"", area})]
        rows.sort(key=lambda row: (row["published_at"], row["observation_id"]), reverse=True)
        return {"observations": rows[:max(1, min(100, int(payload.get("limit", 20))))]}

    def _present(self, observation):
        source = self.sources[observation["source_ref"]]
        now_sec = self.ctx.clock.seconds()
        valid_until = observation.get("valid_until_sec")
        return {
            **deepcopy(observation),
            "source": deepcopy(source),
            "stale": valid_until is not None and now_sec >= valid_until,
            "age_sec": max(0, now_sec - int(observation["published_sec"])),
        }

    def _query_source(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        return {
            "source": deepcopy(self.sources.get(str(payload.get("source_id", ""))))
        }

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        value = self.observations.get(str(payload.get("observation_id", "")))
        return {"observation": self._present(value) if value else None}

    def _query_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        topic = str(payload.get("topic", "")).lower()
        area = str(payload.get("area", ""))
        rows = [
            self._present(value)
            for value in self.observations.values()
            if (not topic or topic in value["topic"].lower())
            and (not area or value["area"] in {"", area})
        ]
        rows.sort(
            key=lambda value: (
                value["source"]["authority"],
                value["published_sec"],
            ),
            reverse=True,
        )
        return {"observations": rows}

    def snapshot(self):
        return {
            "sources": deepcopy(self.sources),
            "observations": deepcopy(self.observations),
            "public_observations": deepcopy(self.public_observations),
        }

    def restore(self, state):
        self.sources = deepcopy(state.get("sources", {}))
        self.observations = deepcopy(state.get("observations", {}))
        self.public_observations = deepcopy(state["public_observations"])
