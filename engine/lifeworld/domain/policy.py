"""Versioned policy rules and official records with one authority."""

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
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, WorldEvents
from ..kernel import CommandPlan, CommandRejected


class PolicySystem(BaseSystem):
    """Own both versioned rules and government-side record projections."""

    name = "policy"
    business_records = (
        BusinessRecordContract(
            "policy.revision",
            "policy_id",
            (
                scalar_field("kind", "scalar.text"),
                scalar_field("policy_id", "scalar.identifier"),
                scalar_field("version", "scalar.integer"),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "policy.search",
                    "policies[]",
                    ("kind", "policy_id", "version"),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.policies: dict[str, dict[str, Any]] = {}
        self.revisions: dict[str, dict[str, Any]] = {}
        self.reference_rules: dict[str, Any] = {}
        self.reference_metadata: dict[str, dict[str, Any]] = {}
        self.records: dict[str, dict[str, list]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "PolicyRegistered",
            self._on_registered,
            subscriber_name=self.name,
            priority=4,
        )
        self.ctx.bus.subscribe(
            WorldEvents.POLICY_CHANGED,
            self._on_world_policy_changed,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("policy.register", self._plan_register)
        registry.register_query("policy.read", self._query_read)
        registry.register_query("policy.search", self._query_search)
        registry.register_query("policy.records.read", self._query_records)

    def _validate_effective_bounds(self, value: dict[str, Any]) -> None:
        for field_name in ("effective_from", "effective_until"):
            timestamp = str(value.get(field_name, "")).strip()
            if timestamp:
                self.ctx.clock.parse_datetime(timestamp, label=f"policy.{field_name}")

    def add(
        self,
        policy_id: str,
        name: str,
        kind: str,
        jurisdiction: str = "*",
        effective_from: str = "",
        effective_until: str = "",
        rules: dict[str, Any] | None = None,
        source_ref: str = "",
        version: int = 1,
    ) -> None:
        policy = {
            "policy_id": policy_id,
            "name": name,
            "kind": kind,
            "jurisdiction": jurisdiction,
            "effective_from": effective_from,
            "effective_until": effective_until,
            "rules": deepcopy(rules or {}),
            "source_ref": source_ref,
            "version": int(version),
        }
        self._validate_effective_bounds(policy)
        self.revisions.setdefault(policy_id, {})[str(version)] = deepcopy(policy)
        self.policies[policy_id] = policy

    def define_policy(self, kind: str, data: Any) -> None:
        """Seed a named rule used by built-in government service surfaces."""
        self.reference_rules[kind] = deepcopy(data)

    def get_policy(self, kind: str, *, jurisdiction: str | None = None) -> Any:
        if kind in self.reference_rules and self.reference_policy_effective(kind):
            region = self.reference_metadata.get(kind, {}).get("jurisdiction", "*")
            if jurisdiction is None or region in {"*", jurisdiction}:
                return deepcopy(self.reference_rules[kind])
        candidates = self._effective_policies(kind, jurisdiction)
        if not candidates:
            return None
        selected = max(candidates, key=lambda value: int(value["version"]))
        return deepcopy(selected["rules"])

    def _source_name(self, value: dict[str, Any]) -> str:
        explicit = str(value.get("source_name", "")).strip()
        if explicit:
            return explicit
        source_ref = str(value.get("source_ref", "")).strip()
        if source_ref and self.ctx.has_system("information"):
            source = self.ctx.get_system("information").sources.get(source_ref, {})
            return str(source.get("name", "")).strip()
        return ""

    def get_policy_metadata(
        self, kind: str, *, jurisdiction: str | None = None
    ) -> dict[str, Any]:
        """Return public provenance for the currently effective policy version."""
        if (
            kind in self.reference_rules
            and self.reference_policy_effective(kind)
            and (
                jurisdiction is None
                or self.reference_metadata.get(kind, {}).get("jurisdiction", "*")
                in {"*", jurisdiction}
            )
        ):
            metadata = deepcopy(self.reference_metadata.get(kind, {}))
            return {
                "policy_name": str(metadata.get("name", "")),
                "jurisdiction": str(metadata.get("jurisdiction", "*")),
                "effective_from": str(metadata.get("effective_from", "")),
                "effective_until": str(metadata.get("effective_until", "")),
                "source_name": self._source_name(metadata),
                "version": int(metadata.get("version", 1)),
            }
        candidates = self._effective_policies(kind, jurisdiction)
        if not candidates:
            return {}
        selected = max(candidates, key=lambda value: int(value["version"]))
        return {
            "policy_name": str(selected.get("name", "")),
            "jurisdiction": str(selected.get("jurisdiction", "*")),
            "effective_from": str(selected.get("effective_from", "")),
            "effective_until": str(selected.get("effective_until", "")),
            "source_name": self._source_name(selected),
            "version": int(selected.get("version", 1)),
        }

    def update_policy(self, kind: str, data: Any) -> None:
        self._apply_reference_policy(kind, data)

    def reference_policy_effective(self, kind: str) -> bool:
        metadata = self.reference_metadata.get(kind)
        if not metadata:
            return True
        return self.effective(
            {
                "effective_from": metadata.get("effective_from", ""),
                "effective_until": metadata.get("effective_until", ""),
            }
        )

    def _apply_reference_policy(
        self,
        kind: str,
        data: Any,
        *,
        source_event: Event | None = None,
    ) -> None:
        previous = deepcopy(self.reference_rules.get(kind))
        current = deepcopy(data)
        self.reference_rules[kind] = current
        metadata = deepcopy(self.reference_metadata.get(kind, {}))
        if source_event is not None:
            payload = source_event.payload
            metadata["kind"] = kind
            for field_name in (
                "name",
                "policy_id",
                "jurisdiction",
                "effective_from",
                "effective_until",
                "source_ref",
                "source_name",
                "version",
            ):
                if field_name in payload:
                    metadata[field_name] = deepcopy(payload[field_name])
            if "source" in payload and "source_name" not in payload:
                metadata["source_name"] = deepcopy(payload["source"])
            metadata["listed"] = bool(str(metadata.get("name", "")).strip())
            self._validate_effective_bounds(metadata)
            self.reference_metadata[kind] = metadata
        self._publish(
            Event(
                SystemEvents.POLICY_UPDATED,
                {
                    "kind": kind,
                    "name": str(metadata.get("name", "")),
                    "effective_from": str(metadata.get("effective_from", "")),
                    "effective_until": str(metadata.get("effective_until", "")),
                    "source_ref": str(metadata.get("source_ref", "")),
                    "source_name": str(metadata.get("source_name", "")),
                    "version": int(metadata.get("version", 1)),
                    "policy_id": str(metadata.get("policy_id", "")),
                    "jurisdiction": str(metadata.get("jurisdiction", "*")),
                    "previous": previous,
                    "current": deepcopy(current),
                    "source_event_id": str(
                        source_event.event_id if source_event else ""
                    ),
                },
                f"system:{self.name}",
                CATEGORY_SYSTEM,
            )
        )

    def get_records(self, user: str) -> dict[str, list]:
        return self.records.setdefault(
            user,
            {"insurance_claims": [], "tax_filings": [], "applications": []},
        )

    def _effective_policies(self, kind="", jurisdiction=None):
        rows = []
        for revisions in self.revisions.values():
            candidates = [
                row
                for row in revisions.values()
                if (not kind or row["kind"] == kind)
                and self.effective(row)
                and (not jurisdiction or row["jurisdiction"] in {"*", jurisdiction})
            ]
            if candidates:
                rows.append(max(candidates, key=lambda row: row["version"]))
        if (
            kind
            and jurisdiction is None
            and len({row["jurisdiction"] for row in rows} - {"*"}) > 1
        ):
            raise CommandRejected(
                "ambiguous_policy_jurisdiction",
                "policy kind has multiple jurisdictions; specify jurisdiction or policy_id",
            )
        if jurisdiction and any(row["jurisdiction"] == jurisdiction for row in rows):
            rows = [row for row in rows if row["jurisdiction"] == jurisdiction]
        return rows

    def effective(self, value: dict[str, Any]) -> bool:
        now = self.ctx.clock.now()
        self._validate_effective_bounds(value)
        if value["effective_from"] and now < self.ctx.clock.parse_datetime(
            value["effective_from"], label="policy.effective_from"
        ):
            return False
        if value["effective_until"] and now >= self.ctx.clock.parse_datetime(
            value["effective_until"], label="policy.effective_until"
        ):
            return False
        return True

    def _plan_register(self, command):
        payload = command.payload
        if (
            not str(payload.get("policy_id", "")).strip()
            or not str(payload.get("name", "")).strip()
            or not str(payload.get("kind", "")).strip()
        ):
            raise CommandRejected("invalid_policy", "policy identity required")
        version = payload.get("version", 1)
        if type(version) is not int or version < 1:
            raise CommandRejected(
                "invalid_policy", "policy version must be a positive integer"
            )
        if str(version) in self.revisions.get(payload["policy_id"], {}):
            raise CommandRejected(
                "policy_revision_exists",
                "published policy revisions cannot be overwritten",
            )
        return CommandPlan(
            {"policy_id": payload["policy_id"]},
            (
                Event(
                    "PolicyRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"policy:{payload['policy_id']}",),
        )

    def _on_registered(self, event):
        payload = event.payload
        self.add(
            payload["policy_id"],
            payload["name"],
            payload["kind"],
            payload.get("jurisdiction", "*"),
            payload.get("effective_from", ""),
            payload.get("effective_until", ""),
            payload.get("rules"),
            payload.get("source_ref", ""),
            payload.get("version", 1),
        )

    def _on_world_policy_changed(self, event: Event) -> None:
        kind = str(event.payload.get("kind", "")).strip()
        if kind:
            self._apply_reference_policy(
                kind,
                event.payload.get("data", event.payload.get("new", {})),
                source_event=event,
            )

    def _present(self, value: dict[str, Any]) -> dict[str, Any]:
        return {**deepcopy(value), "effective": self.effective(value)}

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        value = self.policies.get(str(payload.get("policy_id", "")))
        if value:
            return {"policy": self._present(value)}
        kind = str(payload.get("kind", ""))
        return {
            "policy": self.get_policy(kind, jurisdiction=payload.get("jurisdiction"))
            if kind
            else None
        }

    def _query_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        kind = str(payload.get("kind", ""))
        jurisdiction = str(payload.get("jurisdiction", ""))
        rows = []
        for value in self._effective_policies(kind, jurisdiction):
            if not self.effective(value):
                continue
            if kind and value["kind"] != kind:
                continue
            if jurisdiction and value["jurisdiction"] not in {"*", jurisdiction}:
                continue
            presented = self._present(value)
            presented["source_name"] = self._source_name(value)
            rows.append(presented)
        # Reference policies are updated by ordinary PolicyChanged events.  They
        # are public policy records too, so policy.search must expose the current
        # version instead of making clients know about the private reference map.
        for ref_kind, rules in self.reference_rules.items():
            metadata = dict(self.reference_metadata.get(ref_kind) or {})
            if ref_kind != kind and kind:
                continue
            if not self.reference_policy_effective(ref_kind):
                continue
            ref_jurisdiction = str(metadata.get("jurisdiction", "*"))
            if jurisdiction and ref_jurisdiction not in {"*", jurisdiction}:
                continue
            rows.append(
                self._present(
                    {
                        "policy_id": str(
                            metadata.get("policy_id", f"policy:reference:{ref_kind}")
                        ),
                        "name": str(metadata.get("name", ref_kind)),
                        "kind": ref_kind,
                        "jurisdiction": ref_jurisdiction,
                        "effective_from": str(metadata.get("effective_from", "")),
                        "effective_until": str(metadata.get("effective_until", "")),
                        "source_ref": str(metadata.get("source_ref", "")),
                        "source_name": str(metadata.get("source_name", "")),
                        "version": int(metadata.get("version", 1) or 1),
                        "rules": deepcopy(rules),
                    }
                )
            )
        return {"policies": rows}

    def _query_records(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        return {
            "records": deepcopy(
                self.records.get(
                    actor_ref,
                    {"insurance_claims": [], "tax_filings": [], "applications": []},
                )
            )
        }

    def snapshot(self):
        return {
            "policies": deepcopy(self.policies),
            "revisions": deepcopy(self.revisions),
            "reference_rules": deepcopy(self.reference_rules),
            "reference_metadata": deepcopy(self.reference_metadata),
            "records": deepcopy(self.records),
        }

    def restore(self, state):
        self.policies = deepcopy(state.get("policies", {}))
        self.revisions = deepcopy(state["revisions"])
        self.reference_rules = deepcopy(state.get("reference_rules", {}))
        self.reference_metadata = deepcopy(state.get("reference_metadata", {}))
        self.records = deepcopy(state.get("records", {}))
