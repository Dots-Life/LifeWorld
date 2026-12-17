"""Cross-domain risk incidents with origin, propagation, and recovery."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.async_actions import Interrupt
from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, WorldEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class RiskSystem(BaseSystem):
    name = "risk"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.incidents = {}
        self.disruptions: list[dict[str, Any]] = []

    def register(self):
        for event_type, handler in (
            (WorldEvents.TRAFFIC_ACCIDENT, self._on_external),
            (WorldEvents.SUPPLY_SHOCK, self._on_external),
            (WorldEvents.SUPPLY_RECOVERED, self._on_root_recovery),
            ("EnvironmentConditionChanged", self._on_weather),
            (WorldEvents.HEALTH_PRESSURE_CHANGED, self._on_health_pressure),
            (WorldEvents.INFRASTRUCTURE_DISRUPTED, self._on_infrastructure),
            (WorldEvents.INFRASTRUCTURE_RESTORED, self._on_root_recovery),
            (WorldEvents.NATURAL_HAZARD_STARTED, self._on_natural_hazard),
            (WorldEvents.NATURAL_HAZARD_ENDED, self._on_root_recovery),
            (SystemEvents.OUT_OF_STOCK, self._on_out_of_stock),
            (SystemEvents.PRICE_CHANGED, self._on_price_changed),
            ("RiskIncidentOpened", self._on_opened),
            ("AsyncActionDisrupted", self._on_action_disrupted),
            ("RiskIncidentResolved", self._on_resolved),
        ):
            self.ctx.bus.subscribe(
                event_type,
                handler,
                subscriber_name=self.name,
                priority=6,
            )
        registry = self.ctx.kernel.registry
        registry.register_command("risk.incident.open", self._plan_open)
        registry.register_command("risk.incident.resolve", self._plan_resolve)
        registry.register_query("risk.incidents.read", self._query_incidents)

    def _plan_open(self, command):
        payload = command.payload
        incident_id = str(
            payload.get("incident_id") or f"risk-{command.command_id[:12]}"
        )
        kind = str(payload.get("kind", "")).strip()
        if not kind:
            raise CommandRejected("invalid_incident", "risk kind required")
        value = self._incident_value(
            incident_id,
            kind,
            str(payload.get("area", "")),
            str(payload.get("severity", "medium")),
            str(payload.get("source_event", "")),
            list(payload.get("affects") or []),
            str(payload.get("detail", "")),
        )
        recovery_after_sec = int(payload.get("recovery_after_sec", 0))
        schedules = self._recovery_schedule(incident_id, recovery_after_sec)
        return CommandPlan(
            {"incident_id": incident_id, "status": "active"},
            (Event("RiskIncidentOpened", value, command.source, CATEGORY_SYSTEM),),
            schedules,
            changed_refs=(f"risk:{incident_id}",),
        )

    def _plan_resolve(self, command):
        incident_id = str(command.payload.get("incident_id", ""))
        if incident_id not in self.incidents:
            raise CommandRejected("incident_not_found", "incident required")
        if self.incidents[incident_id]["status"] != "active":
            return CommandPlan({"incident_id": incident_id, "status": "resolved"})
        return CommandPlan(
            {"incident_id": incident_id, "status": "resolved"},
            (
                Event(
                    "RiskIncidentResolved",
                    {"incident_id": incident_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"risk:{incident_id}",),
        )

    @staticmethod
    def _incident_value(
        incident_id,
        kind,
        area,
        severity,
        source_event,
        affects,
        detail="",
    ):
        return {
            "incident_id": incident_id,
            "kind": kind,
            "area": area,
            "severity": severity,
            "source_event": source_event,
            "affects": affects,
            "detail": detail,
        }

    def _recovery_schedule(self, incident_id: str, delay_sec: int):
        if delay_sec <= 0:
            return ()
        return (
            ScheduleRequest(
                self.ctx.clock.seconds() + delay_sec,
                CommandEnvelope(
                    "risk.incident.resolve",
                    {"incident_id": incident_id},
                    source="system:risk",
                    aggregate_ref=f"risk:{incident_id}",
                ),
                self.name,
                priority=15,
                dedupe_key=f"risk-recover:{incident_id}",
            ),
        )

    def _open_from_event(self, event, kind, affects, recovery=0):
        reference = str(
            event.payload.get("disruption_ref")
            or event.payload.get("hazard_ref")
            or event.payload.get("event_ref")
            or event.event_id
        )
        incident_id = f"{kind}:{reference}"
        if incident_id in self.incidents:
            return
        value = self._incident_value(
            incident_id,
            kind,
            str(event.payload.get("area", "")),
            str(event.payload.get("severity", "medium")),
            str(event.event_id),
            list(affects),
        )
        self._publish(
            Event(
                "RiskIncidentOpened",
                value,
                "system:risk",
                CATEGORY_SYSTEM,
            )
        )
        for schedule in self._recovery_schedule(incident_id, recovery):
            self.ctx.kernel.scheduler.schedule(schedule)

    def _on_external(self, event):
        if event.type == WorldEvents.TRAFFIC_ACCIDENT:
            self._open_from_event(
                event,
                "traffic_accident",
                ["mobility", "workforce", "reservations", "fulfillment"],
                int(event.payload.get("duration_min", 0)) * 60,
            )
            return
        self._open_from_event(
            event,
            "supply_disruption",
            ["inventory", "market", "supply_chain"],
            int(event.payload.get("duration_days", 0)) * 86400,
        )

    def _on_health_pressure(self, event):
        area = str(event.payload["area"])
        level = str(event.payload["level"]).lower()
        if level in {"normal", "low", "recovered"}:
            self._resolve_matching(kind_prefix="health_pressure", area=area)
            return
        self._open_from_event(
            event,
            "health_pressure",
            ["health", "institutions", "workforce", "reservations"],
            0,
        )

    def _on_infrastructure(self, event):
        kind = str(event.payload["kind"])
        affects = list(
            event.payload.get("affects")
            or ["mobility", "institutions", "communications", "supply_chain"]
        )
        self._open_from_event(
            event,
            f"infrastructure_{kind}",
            affects,
            int(event.payload.get("duration_sec", 0)),
        )

    def _on_natural_hazard(self, event):
        kind = str(event.payload["kind"])
        affects = list(
            event.payload.get("affects")
            or [
                "mobility",
                "health",
                "institutions",
                "workforce",
                "inventory",
                "supply_chain",
            ]
        )
        self._open_from_event(
            event,
            f"natural_hazard_{kind}",
            affects,
            int(event.payload.get("duration_sec", 0)),
        )

    def _on_root_recovery(self, event):
        if event.type == WorldEvents.SUPPLY_RECOVERED:
            prefix = "supply_disruption"
            reference = str(event.payload.get("disruption_ref", ""))
        elif event.type == WorldEvents.INFRASTRUCTURE_RESTORED:
            prefix = f"infrastructure_{event.payload['kind']}"
            reference = str(event.payload["disruption_ref"])
        else:
            prefix = f"natural_hazard_{event.payload['kind']}"
            reference = str(event.payload["hazard_ref"])
        if reference:
            incident_id = f"{prefix}:{reference}"
            value = self.incidents.get(incident_id)
            if value and value["status"] == "active":
                self._publish(
                    Event(
                        "RiskIncidentResolved",
                        {"incident_id": incident_id},
                        "system:risk",
                        CATEGORY_SYSTEM,
                    )
                )
            return
        self._resolve_matching(
            kind_prefix=prefix,
            area=str(event.payload.get("area", "")),
        )

    def _resolve_matching(self, *, kind_prefix: str, area: str) -> None:
        for incident_id, value in list(self.incidents.items()):
            if (
                value["status"] == "active"
                and value["kind"].startswith(kind_prefix)
                and (not area or value["area"] == area)
            ):
                self._publish(
                    Event(
                        "RiskIncidentResolved",
                        {"incident_id": incident_id},
                        "system:risk",
                        CATEGORY_SYSTEM,
                    )
                )

    def _on_weather(self, event):
        if event.payload["dimension"] != "weather":
            return
        condition = event.payload["condition"]
        kind = "weather_" + condition
        impacts = self.model_parameters["weather_impacts"].get(condition)
        current = [
            row
            for row in self.incidents.values()
            if row["status"] == "active"
            and row["area"] == event.payload["area"]
            and row["kind"].startswith("weather_")
        ]
        for row in current:
            if not impacts or row["kind"] != kind:
                self._publish(
                    Event(
                        "RiskIncidentResolved",
                        {"incident_id": row["incident_id"]},
                        "system:risk",
                        CATEGORY_SYSTEM,
                    )
                )
        if impacts and not any(row["kind"] == kind for row in current):
            self._open_from_event(event, kind, impacts)

    def _on_out_of_stock(self, event):
        entity_id = event.payload.get("entity_id")
        if not entity_id:
            return
        for action in self.ctx.async_queue.pending_depending_on(entity_id):
            self._interrupt(
                action,
                "supply_disruption",
                f"供应商通知：{action.description} 所用的货已售罄，需要改选替代品才能继续。",
                int(self.model_parameters["resourcing_delay_sec"]),
                event.type,
                entity_id,
            )

    def _on_price_changed(self, event):
        old, new = event.payload.get("old_price"), event.payload.get("new_price")
        if not old or not new:
            return
        change = (new - old) / old
        if abs(change) < self.model_parameters["price_shock_threshold"]:
            return
        keys = [
            key
            for key in (event.payload.get("category"), event.payload.get("entity_id"))
            if key
        ]
        for key in keys:
            for action in self.ctx.async_queue.pending_depending_on(key):
                direction = "上涨" if change > 0 else "下调"
                self._interrupt(
                    action,
                    "price_change",
                    f"供应商通知：{action.description} 的报价已{direction}"
                    f"{abs(change) * 100:.0f}%（¥{old:.0f} → ¥{new:.0f}），需要确认是否按新价格继续。",
                    int(self.model_parameters["reprice_delay_sec"]),
                    event.type,
                    key,
                )

    def _interrupt(self, action, kind, prompt, delay_sec, cause, entity_id):
        if action.interrupt and not action.interrupt.satisfied:
            return
        self._publish(
            Event(
                "AsyncActionDisruptionRequested",
                {
                    "ref": action.ref,
                    "cause": cause,
                    "entity_id": entity_id,
                    "interrupt": Interrupt(
                        kind=kind,
                        at_sec=self.ctx.clock.seconds(),
                        prompt=prompt,
                        delay_sec=delay_sec,
                    ).to_dict(),
                },
                "system:risk",
                CATEGORY_SYSTEM,
            )
        )

    def _on_action_disrupted(self, event):
        self.disruptions.append({**deepcopy(event.payload), "at": self.ctx.clock.iso()})

    def _on_opened(self, event):
        self.incidents[event.payload["incident_id"]] = {
            **deepcopy(event.payload),
            "status": "active",
            "opened_at": self.ctx.clock.iso(),
            "resolved_at": "",
        }

    def _on_resolved(self, event):
        value = self.incidents.get(event.payload["incident_id"])
        if value is None:
            return
        value["status"] = "resolved"
        value["resolved_at"] = self.ctx.clock.iso()

    def active(self, domain, area=""):
        return [
            value
            for value in self.incidents.values()
            if value["status"] == "active"
            and domain in value["affects"]
            and (not area or not value["area"] or value["area"] == area)
        ]

    def _query_incidents(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        domain = str(payload.get("domain", ""))
        area = str(payload.get("area", ""))
        return {
            "incidents": [
                deepcopy(value)
                for value in self.incidents.values()
                if (not domain or domain in value["affects"])
                and (not area or value["area"] == area)
            ]
        }

    def snapshot(self):
        return {
            "incidents": deepcopy(self.incidents),
            "disruptions": deepcopy(self.disruptions),
        }

    def restore(self, state):
        self.incidents = deepcopy(state.get("incidents", {}))
        self.disruptions = deepcopy(state.get("disruptions", []))
