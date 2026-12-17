"""Domain-owned regional inputs, resolved against explicit geographic selectors.

A newer observation replaces the previous value for the same area. Overlapping
areas use the most restrictive value, never multiply the same hazard twice.
"""

from __future__ import annotations

from copy import deepcopy
from .regional_impacts import regional_driver_component


class RegionalResourceOwner:
    regional_driver_event_types = ()

    def __init__(self, ctx):
        super().__init__(ctx)
        self.regional_inputs = {}

    @property
    def owner_ref(self):
        return f"meso-owner:{self.name}"

    def apply_regional_drivers(self, events):
        receipts = []
        for event in events:
            component, field = regional_driver_component(event.type)
            area = event.payload["area"]
            row = {
                "area": area,
                "component": component,
                "value": float(event.payload[field]),
                "unit": "ratio",
                "event_id": event.event_id,
                "at_sec": event.at_sec,
                "causal_node_ref": event.causal_node_ref,
            }
            self.regional_inputs.setdefault(component, {})[area] = row
            receipts.append(
                {
                    **deepcopy(row),
                    "owner_ref": self.owner_ref,
                    "status": "input_activated",
                }
            )
        return tuple(receipts)

    def regional_value(self, place_id, component):
        if not self.ctx.has_system("simulation"):
            return None
        host = self.ctx.get_system("simulation")
        if not host.regional_impact_layers.meso_enabled:
            return None
        areas = host.regional_areas_for_place(place_id)
        rows = self.regional_inputs.get(component, {})
        values = [rows[area]["value"] for area in areas if area in rows]
        if not values:
            return None
        return (
            max(values) if component == "workforce_attendance_pressure" else min(values)
        )

    def regional_snapshot(self):
        return deepcopy(self.regional_inputs)

    def regional_restore(self, state):
        self.regional_inputs = deepcopy(state["regional_inputs"])
