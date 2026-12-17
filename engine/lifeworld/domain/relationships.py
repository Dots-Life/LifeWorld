"""Authoritative social, family, and professional relationships."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class RelationshipSystem(BaseSystem):
    name = "relationships"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.relationships: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "RelationshipRegistered",
            self._on_registered,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "RelationshipEnded",
            self._on_ended,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("relationship.register", self._plan_register)
        registry.register_command("relationship.end", self._plan_end)
        registry.register_query("relationship.list", self._query_list)
        registry.register_query("relationship.check", self._query_check)

    def add(
        self,
        relationship_id: str,
        subject_ref: str,
        related_ref: str,
        kind: str,
        *,
        since: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Store relationship truth only; builders initialize topology separately.

        At runtime the network owner consumes the same committed relationship
        event, so this owner never reaches into network state.
        """
        self.relationships[relationship_id] = {
            "relationship_id": relationship_id,
            "subject_ref": subject_ref,
            "related_ref": related_ref,
            "kind": kind,
            "since": since,
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }

    def _plan_register(self, command):
        payload = command.payload
        required = ("relationship_id", "subject_ref", "related_ref", "kind")
        if any(not str(payload.get(key, "")).strip() for key in required):
            raise CommandRejected(
                "invalid_relationship",
                "relationship identity, endpoints, and kind are required",
            )
        return CommandPlan(
            {"relationship_id": payload["relationship_id"]},
            (
                Event(
                    "RelationshipRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"relationship:{payload['relationship_id']}",),
        )

    def _plan_end(self, command):
        relationship_id = str(command.payload.get("relationship_id", ""))
        relationship = self.relationships.get(relationship_id)
        if not relationship or not relationship["active"]:
            raise CommandRejected("relationship_not_found", "relationship is unavailable")
        if command.actor_ref not in {
            relationship["subject_ref"],
            relationship["related_ref"],
        }:
            raise CommandRejected("relationship_forbidden", "actor is not a party")
        return CommandPlan(
            {"relationship_id": relationship_id, "status": "ended"},
            (
                Event(
                    "RelationshipEnded",
                    {"relationship_id": relationship_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"relationship:{relationship_id}",),
        )

    def _on_registered(self, event):
        payload = event.payload
        self.add(
            str(payload["relationship_id"]),
            str(payload["subject_ref"]),
            str(payload["related_ref"]),
            str(payload["kind"]),
            since=str(payload.get("since", "")),
            attributes=dict(payload.get("attributes") or {}),
        )

    def _on_ended(self, event):
        relationship_id = event.payload["relationship_id"]
        self.relationships[relationship_id]["active"] = False

    def _visible(self, relationship, actor_ref):
        return actor_ref in {
            relationship["subject_ref"],
            relationship["related_ref"],
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        subject_ref = str(payload.get("subject_ref") or actor_ref)
        kind = str(payload.get("kind", ""))
        if subject_ref != actor_ref:
            return {"relationships": []}
        return {
            "relationships": [
                deepcopy(value)
                for value in self.relationships.values()
                if value["active"]
                and self._visible(value, actor_ref)
                and (not kind or value["kind"] == kind)
            ]
        }

    def _query_check(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        related_ref = str(payload.get("related_ref", ""))
        kind = str(payload.get("kind", ""))
        matches = [
            value
            for value in self.relationships.values()
            if value["active"]
            and self._visible(value, actor_ref)
            and related_ref in {value["subject_ref"], value["related_ref"]}
            and (not kind or value["kind"] == kind)
        ]
        return {"exists": bool(matches), "relationships": deepcopy(matches)}

    def snapshot(self):
        return {"relationships": deepcopy(self.relationships)}

    def restore(self, state):
        self.relationships = deepcopy(state.get("relationships", {}))
