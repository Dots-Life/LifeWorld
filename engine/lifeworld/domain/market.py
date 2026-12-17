"""Supply & Demand system — price emergence.

This is the system that makes "concert → taxi/hotel prices rise" happen WITHOUT
anyone hardcoding that rule. It maintains, per (area, category), a base price
plus supply and demand levels. The current price is a pure function of the
supply/demand ratio:

    price = base_price * (demand / supply) ** elasticity

World events (holidays, concerts, weather) shift *demand*. The inventory system
shifts *supply* (via StockLow/StockRestored). Price is never set directly — it
emerges from the ratio. This is the BazaarBot / Doran-Parberry pattern adapted
to a life-services world.

The system publishes PriceChanged whenever a computed price crosses a
meaningful threshold, so downstream systems (UGC generating "prices are crazy"
posts and communication notifications) can react — again, emergently.
"""

from __future__ import annotations

from copy import deepcopy
from math import isfinite
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents
from ..kernel import CommandPlan, CommandRejected


class MarketSystem(BaseSystem):
    """Authoritative market cells, price formation, and price history."""

    name = "market"

    def __init__(self, ctx):
        super().__init__(ctx)
        # market[area][category] = {base_price, supply, demand, elasticity}
        self.market: dict[str, dict[str, dict[str, float]]] = {}
        # Last announced price, to detect meaningful changes.
        self._last_price: dict[tuple[str, str], float] = {}
        # The weather multiplier currently applied per area, so the next front
        # can lift it off instead of compounding with it.
        self._weather: dict[str, dict[str, float]] = {}
        # Exogenous start/end pairs own the exact multipliers they applied.
        # Stable refs make duplicate starts and delayed/revised end payloads
        # idempotent, and the state is included in snapshot/replay.
        self._holiday_effects: dict[str, list[tuple[str, str, float]]] = {}
        self._concert_effects: dict[str, list[tuple[str, str, float]]] = {}
        self._stock_shortages: dict[str, dict[str, dict[str, int]]] = {}

    # ---- setup ----

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "MarketCellDefined",
            self._on_defined,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "EnvironmentConditionChanged",
            self._on_weather,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            SystemEvents.STOCK_LOW,
            self._on_stock_low,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            SystemEvents.OUT_OF_STOCK,
            self._on_stock_low,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            SystemEvents.STOCK_RESTORED,
            self._on_stock_restored,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("market.cell.define", self._plan_define)
        registry.register_command(
            "market.pressure.background.set", self._plan_background_pressure
        )
        registry.register_command("market.frame.commit", self._plan_frame)
        registry.register_command("market.effect.set", self._plan_effect)
        self.ctx.bus.subscribe(
            "MarketBackgroundPressureAdjusted",
            self._on_background_pressure,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "MarketFrameCommitted",
            self._on_frame,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "MarketEffectSet",
            self._on_effect_set,
            subscriber_name=self.name,
            priority=5,
        )
        registry.register_query("market.price.read", self._query_price)
        registry.register_query("market.state.read", self._query_state)

    def _plan_define(self, command):
        payload = command.payload
        area = str(payload.get("area", "")).strip()
        category = str(payload.get("category", "")).strip()
        if not area or not category or float(payload.get("base_price", 0)) <= 0:
            raise CommandRejected(
                "invalid_market_cell",
                "area, category, and positive base price are required",
            )
        self._shortage_multiplier(
            payload.get("inventory_shortage_supply_multiplier", 1.0)
        )
        return CommandPlan(
            {"area": area, "category": category, "status": "defined"},
            (
                Event(
                    "MarketCellDefined", dict(payload), command.source, CATEGORY_SYSTEM
                ),
            ),
            changed_refs=(f"market:{area}:{category}",),
        )

    def _plan_background_pressure(self, command):
        payload = command.payload
        area = str(payload.get("area", "")).strip()
        category = str(payload.get("category", "")).strip()
        if self.get_market_state(area, category) is None:
            raise CommandRejected("market_cell_not_found", "market cell unavailable")
        demand = float(payload.get("demand", -1))
        supply = float(payload.get("supply", -1))
        if demand < 0 or supply <= 0:
            raise CommandRejected(
                "invalid_market_pressure",
                "nonnegative demand and positive supply required",
            )
        return CommandPlan(
            {"area": area, "category": category, "demand": demand, "supply": supply},
            (
                Event(
                    "MarketBackgroundPressureAdjusted",
                    {
                        "area": area,
                        "category": category,
                        "demand": demand,
                        "supply": supply,
                        "cause": str(payload.get("cause", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"market:{area}:{category}",),
        )

    def _plan_effect(self, command):
        payload = command.payload
        area = str(payload.get("area", "")).strip()
        category = str(payload.get("category", "")).strip()
        effect_id = str(payload.get("effect_id", "")).strip()
        if self.get_market_state(area, category) is None or not effect_id:
            raise CommandRejected(
                "invalid_market_effect", "known cell and effect_id required"
            )
        if effect_id.startswith(("stock:", "weather:", "holiday:", "concert:")):
            raise CommandRejected(
                "reserved_market_effect",
                "effect identity belongs to a domain signal reducer",
            )
        demand = float(payload.get("demand_multiplier", 1.0))
        supply = float(payload.get("supply_multiplier", 1.0))
        half_life = float(payload.get("half_life_sec", 0.0))
        if any(
            not isfinite(value) or value < 0 for value in (demand, supply, half_life)
        ):
            raise CommandRejected(
                "invalid_market_effect", "multipliers and half_life must be nonnegative"
            )
        return CommandPlan(
            {"effect_id": effect_id, "area": area, "category": category},
            (
                Event(
                    "MarketEffectSet",
                    {
                        "effect_id": effect_id,
                        "area": area,
                        "category": category,
                        "demand_multiplier": demand,
                        "supply_multiplier": supply,
                        "half_life_sec": half_life,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"market:{area}:{category}",),
        )

    def _plan_frame(self, command):
        """Atomically preflight and commit a complete background market frame."""
        raw = command.payload.get("cells")
        if not isinstance(raw, dict) or not raw:
            raise CommandRejected(
                "invalid_market_frame", "cells must be a non-empty object"
            )
        cells = {}
        for key, value in sorted(raw.items(), key=lambda item: str(item[0])):
            if not isinstance(value, dict):
                raise CommandRejected(
                    "invalid_market_frame", "cell values must be objects"
                )
            area = str(value.get("area", ""))
            category = str(value.get("category", ""))
            if (not area or not category) and "|" in str(key):
                area, category = str(key).split("|", 1)
            if self.get_market_state(area, category) is None:
                raise CommandRejected(
                    "market_cell_not_found", f"unknown market cell: {area}:{category}"
                )
            demand = float(value.get("demand", -1))
            supply = float(value.get("supply", -1))
            if demand < 0 or supply <= 0:
                raise CommandRejected(
                    "invalid_market_pressure",
                    "nonnegative demand and positive supply required",
                )
            cells[f"{area}|{category}"] = {
                "area": area,
                "category": category,
                "demand": demand,
                "supply": supply,
            }
        return CommandPlan(
            {"cell_count": len(cells)},
            (
                Event(
                    "MarketFrameCommitted",
                    {
                        "cells": cells,
                        "bucket_sec": int(
                            command.payload.get("bucket_sec", self.ctx.clock.seconds())
                        ),
                        "cause": str(command.payload.get("cause", "background")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=tuple(
                f"market:{value['area']}:{value['category']}"
                for value in cells.values()
            ),
        )

    def _on_background_pressure(self, event):
        payload = event.payload
        self.set_background_pressure(
            str(payload["area"]),
            str(payload["category"]),
            float(payload["demand"]),
            float(payload["supply"]),
            event,
        )

    def _on_effect_set(self, event):
        payload = event.payload
        self._set_effect(
            str(payload["effect_id"]),
            str(payload["area"]),
            str(payload["category"]),
            demand_multiplier=float(payload.get("demand_multiplier", 1.0)),
            supply_multiplier=float(payload.get("supply_multiplier", 1.0)),
            half_life_sec=float(payload.get("half_life_sec", 0.0)),
            created_at_sec=event.at_sec,
        )

    def _on_frame(self, event):
        for value in event.payload["cells"].values():
            self.set_background_pressure(
                str(value["area"]),
                str(value["category"]),
                float(value["demand"]),
                float(value["supply"]),
                event,
            )

    def _on_defined(self, event):
        payload = event.payload
        self.define_market(
            str(payload["area"]),
            str(payload["category"]),
            float(payload["base_price"]),
            int(payload.get("supply", 1)),
            int(payload.get("demand", 1)),
            float(payload.get("elasticity", 0.4)),
            inventory_shortage_supply_multiplier=payload.get(
                "inventory_shortage_supply_multiplier", 1.0
            ),
        )

    def _query_price(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        area = str(payload.get("area", ""))
        category = str(payload.get("category", ""))
        return {
            "area": area,
            "category": category,
            "price": self.get_price(area, category),
        }

    def _query_state(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        value = self.get_market_state(
            str(payload.get("area", "")),
            str(payload.get("category", "")),
        )
        return {"market": deepcopy(value)}

    # ---- public queries (used by apps) ----

    def define_market(
        self,
        area: str,
        category: str,
        base_price: float,
        supply: int,
        demand: int,
        elasticity: float = 0.4,
        *,
        inventory_shortage_supply_multiplier: float = 1.0,
    ) -> None:
        """Seed a market cell. Called during data generation."""
        shortage_multiplier = self._shortage_multiplier(
            inventory_shortage_supply_multiplier
        )
        self.market.setdefault(area, {})[category] = {
            "base_price": base_price,
            "supply": max(1, supply),
            "demand": max(0, demand),
            "elasticity": elasticity,
            "inventory_shortage_supply_multiplier": shortage_multiplier,
            "background_demand": max(0.0, float(demand)),
            "background_supply": max(1.0, float(supply)),
            "effects": {},
        }
        self._sync_stock_effect(area, category)
        # Seed the last-announced price with the baseline so the FIRST real
        # demand shift is measured against it (otherwise the first move is
        # silently swallowed as "no change from itself").
        self._last_price[(area, category)] = self.get_price(area, category)

    def get_price(self, area: str, category: str) -> float:
        cell = self._cell(area, category)
        if cell is None:
            raise CommandRejected(
                "market_cell_not_found", "no price model is declared for this market"
            )
        # Evaluate declared decay on a copy: reading a price cannot write the
        # market owner or make later behavior depend on how often Apps poll.
        cell = deepcopy(cell)
        self._decay_effects(cell)
        supply = max(1.0, cell["supply"])
        demand = max(1.0, cell["demand"])
        ratio = demand / supply
        price = cell["base_price"] * (ratio ** cell["elasticity"])
        return round(price, 2)

    def set_background_pressure(
        self, area: str, category: str, demand: float, supply: float, cause: Event
    ) -> None:
        cell = self._cell(area, category)
        if cell is None:
            return
        self._ensure_components(cell)
        cell["background_demand"] = max(0.0, float(demand))
        cell["background_supply"] = max(1.0, float(supply))
        self._recompute(cell)
        self._maybe_announce(area, category, cause)

    def get_market_state(self, area: str, category: str) -> dict[str, Any] | None:
        cell = self._cell(area, category)
        if cell is None:
            return None
        cell = deepcopy(cell)
        self._decay_effects(cell)
        self._recompute(cell, decay=False)
        price = (
            cell["base_price"]
            * (max(1.0, cell["demand"]) / max(1.0, cell["supply"]))
            ** cell["elasticity"]
        )
        return {**cell, "current_price": round(price, 2)}

    # ---- event handlers ----

    def _on_holiday_started(self, event: Event) -> None:
        holiday_ref = str(event.payload["holiday_ref"])
        if holiday_ref in self._holiday_effects:
            return
        effects = list(self._holiday_effect(event))
        self._holiday_effects[holiday_ref] = effects
        for area, category, multiplier in effects:
            self._set_effect(
                f"holiday:{holiday_ref}:{area}:{category}",
                area,
                category,
                demand_multiplier=multiplier,
            )
            self._maybe_announce(area, category, cause=event)

    def _on_holiday_ended(self, event: Event) -> None:
        effects = self._holiday_effects.pop(str(event.payload["holiday_ref"]), None)
        if effects is None:
            return
        for area, category, multiplier in effects:
            cell = self._cell(area, category)
            if cell is None:
                continue
            self._remove_effect(
                f"holiday:{event.payload['holiday_ref']}:{area}:{category}",
                area,
                category,
            )
            self._maybe_announce(area, category, cause=event)

    def _holiday_effect(self, event: Event):
        for area, categories in self._iter_areas(event.payload["areas"]):
            for category, multiplier in self.model_parameters[
                "holiday_demand_multipliers"
            ].items():
                if category in categories:
                    yield area, category, multiplier

    def _on_concert(self, event: Event) -> None:
        """Apply one bounded crowd effect exactly once per event_ref."""
        event_ref = str(event.payload["event_ref"])
        if event_ref in self._concert_effects:
            return
        effects = list(self._concert_effect(event))
        self._concert_effects[event_ref] = effects
        for area, category, multiplier in effects:
            self._set_effect(
                f"concert:{event_ref}:{area}:{category}",
                area,
                category,
                demand_multiplier=multiplier,
            )
            self._maybe_announce(area, category, cause=event)

    def _on_concert_ended(self, event: Event) -> None:
        effects = self._concert_effects.pop(str(event.payload["event_ref"]), None)
        if effects is None:
            return
        for area, category, multiplier in effects:
            cell = self._cell(area, category)
            if cell is None:
                continue
            self._remove_effect(
                f"concert:{event.payload['event_ref']}:{area}:{category}",
                area,
                category,
            )
            self._maybe_announce(area, category, cause=event)

    def _concert_effect(self, event: Event):
        """The (area, category, multiplier) triples one gig implies.

        Derived from the payload alone, so the end event recomputes exactly
        what the start applied without anything needing to be remembered.
        """
        venue_area = event.payload.get("area")
        attendees = float(event.payload.get("attendees", 0) or 0)
        # A sell-out arena is worth roughly a doubling of local demand, not
        # thirty times it. 10k attendees is the reference crowd.
        intensity = min(
            1.0, attendees / self.model_parameters["concert_reference_attendees"]
        )
        for area in event.payload.get("nearby_areas", [venue_area]):
            cats = self.market.get(area, {})
            for cat, share in self.model_parameters["concert_demand_share"].items():
                if cat in cats:
                    yield (
                        area,
                        cat,
                        1.0
                        + intensity * share * self.model_parameters["concert_scale"],
                    )

    def _on_weather(self, event: Event) -> None:
        if event.payload["dimension"] != "weather":
            return
        """Weather *replaces* the weather, it does not stack on top of it.

        Each area carries whatever multiplier its current conditions imply;
        a new front lifts the old one off before laying its own down. Without
        that bookkeeping every shower ratcheted taxi demand up another 2x and
        never gave it back, so after a simulated month prices had run away for
        no reason anyone could point at.
        """
        area = event.payload.get("area")
        cats = self.market.get(area, {})
        if not cats:
            return
        previous = self._weather.pop(area, {})
        for cat, mult in previous.items():
            if cat in cats and mult:
                self._remove_effect(f"weather:{area}", area, cat)

        mults = self.model_parameters["weather_demand_multipliers"].get(
            event.payload.get("condition"), {}
        )
        applied = {}
        for cat, mult in mults.items():
            if cat in cats:
                self._set_effect(f"weather:{area}", area, cat, demand_multiplier=mult)
                applied[cat] = mult
        if applied:
            self._weather[area] = applied

        for cat in set(previous) | set(applied):
            if cat in cats:
                self._maybe_announce(area, cat, cause=event)

    @staticmethod
    def _shortage_multiplier(value):
        if type(value) not in (int, float) or not isfinite(value) or not 0 < value <= 1:
            raise CommandRejected(
                "invalid_market_cell",
                "inventory_shortage_supply_multiplier must be in (0, 1]",
            )
        return float(value)

    def _on_stock_low(self, event: Event) -> None:
        area, cat = event.payload.get("area", ""), event.payload.get("category", "")
        if not area or not cat:
            return
        shortages = self._stock_shortages.setdefault(area, {}).setdefault(cat, {})
        shortages[event.payload["entity_id"]] = int(event.payload.get("available", 0))
        self._sync_stock_effect(area, cat)
        self._maybe_announce(area, cat, cause=event)

    def _on_stock_restored(self, event: Event) -> None:
        if event.payload["available"] <= event.payload["threshold"]:
            self._on_stock_low(event)
            return
        area, cat = event.payload.get("area", ""), event.payload.get("category", "")
        shortages = self._stock_shortages.get(area, {}).get(cat, {})
        shortages.pop(event.payload["entity_id"], None)
        if not shortages:
            self._stock_shortages.get(area, {}).pop(cat, None)
        if not self._stock_shortages.get(area):
            self._stock_shortages.pop(area, None)
        self._sync_stock_effect(area, cat)
        self._maybe_announce(area, cat, cause=event)

    def _sync_stock_effect(self, area: str, category: str) -> None:
        cell = self._cell(area, category)
        if cell is None:
            return
        effect_id = f"stock:{area}:{category}"
        multiplier = cell["inventory_shortage_supply_multiplier"]
        if self._stock_shortages.get(area, {}).get(category) and multiplier < 1:
            # One declared category indicator, retaining all contributing items.
            # Adding a second SKU does not square an arbitrary multiplier.
            self._set_effect(effect_id, area, category, supply_multiplier=multiplier)
        else:
            self._remove_effect(effect_id, area, category)

    # ---- helpers ----

    def _cell(self, area: str, category: str) -> dict[str, float] | None:
        return self.market.get(area, {}).get(category)

    @staticmethod
    def _ensure_components(cell: dict[str, Any]) -> None:
        cell.setdefault("background_demand", float(cell.get("demand", 0.0)))
        cell.setdefault("background_supply", float(cell.get("supply", 1.0)))
        cell.setdefault("effects", {})

    @staticmethod
    def _effect_multiplier(cell: dict[str, Any], component: str) -> float:
        value = 1.0
        for effect in (cell.get("effects") or {}).values():
            value *= max(0.0, float(effect.get(f"{component}_multiplier", 1.0)))
        return value

    def _decay_effects(self, cell: dict[str, Any], now_sec: int | None = None) -> None:
        now = self.ctx.clock.seconds() if now_sec is None else int(now_sec)
        changed = False
        for effect in (cell.get("effects") or {}).values():
            half_life = float(effect.get("half_life_sec", 0.0))
            if half_life <= 0:
                continue
            elapsed = max(0, now - int(effect.get("created_at_sec", now)))
            factor = 2.0 ** (-elapsed / half_life)
            for name in ("demand_multiplier", "supply_multiplier"):
                original = float(effect.get("base_" + name, effect.get(name, 1.0)))
                value = 1.0 + (original - 1.0) * factor
                if abs(value - original) > 1e-15:
                    effect[name] = value
                    changed = True
        if changed:
            self._recompute(cell, decay=False)

    def _recompute(self, cell: dict[str, Any], *, decay: bool = True) -> None:
        self._ensure_components(cell)
        if decay:
            self._decay_effects(cell)
        cell["demand"] = max(
            0.0,
            float(cell["background_demand"]) * self._effect_multiplier(cell, "demand"),
        )
        cell["supply"] = max(
            1.0,
            float(cell["background_supply"]) * self._effect_multiplier(cell, "supply"),
        )

    def _set_effect(
        self,
        effect_id: str,
        area: str,
        category: str,
        *,
        demand_multiplier: float = 1.0,
        supply_multiplier: float = 1.0,
        half_life_sec: float = 0.0,
        created_at_sec: int | None = None,
    ) -> None:
        cell = self._cell(area, category)
        if cell is None:
            return
        self._ensure_components(cell)
        cell["effects"][effect_id] = {
            "demand_multiplier": float(demand_multiplier),
            "supply_multiplier": float(supply_multiplier),
            "base_demand_multiplier": float(demand_multiplier),
            "base_supply_multiplier": float(supply_multiplier),
            "half_life_sec": max(0.0, float(half_life_sec)),
            "created_at_sec": int(
                self.ctx.clock.seconds() if created_at_sec is None else created_at_sec
            ),
        }
        self._recompute(cell)

    def _remove_effect(self, effect_id: str, area: str, category: str) -> None:
        cell = self._cell(area, category)
        if cell is None:
            return
        self._ensure_components(cell)
        cell["effects"].pop(effect_id, None)
        self._recompute(cell)

    def _iter_areas(self, areas):
        if areas == "*":
            yield from self.market.items()
            return
        values = [areas] if isinstance(areas, str) else areas
        for area in values:
            if area in self.market:
                yield area, self.market[area]

    def _maybe_announce(self, area: str, category: str, cause: Event) -> None:
        """Publish PriceChanged if the price moved past the threshold."""
        # Inventory can exist without a modeled market price. Its stock fact
        # remains valid, but cannot establish a PriceChanged observation.
        if self._cell(area, category) is None:
            return
        new_price = self.get_price(area, category)
        key = (area, category)
        old_price = self._last_price.get(key, new_price)
        self._last_price[key] = new_price
        if old_price <= 0:
            return
        if (
            abs(new_price - old_price) / old_price
            >= self.model_parameters["price_change_threshold"]
        ):
            self._publish(
                Event(
                    type=SystemEvents.PRICE_CHANGED,
                    payload={
                        "area": area,
                        "category": category,
                        "old_price": old_price,
                        "new_price": new_price,
                        "cause": cause.type,
                    },
                    source=f"system:{self.name}",
                    category="system",
                )
            )

    # ---- snapshot ----

    def snapshot(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "last_price": {f"{a}|{c}": p for (a, c), p in self._last_price.items()},
            "weather": self._weather,
            "holiday_effects": self._holiday_effects,
            "concert_effects": self._concert_effects,
            "stock_shortages": self._stock_shortages,
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.market = deepcopy(state.get("market", {}))
        self._stock_shortages = deepcopy(state["stock_shortages"])
        self._last_price = {
            tuple(k.split("|", 1)): v for k, v in state.get("last_price", {}).items()
        }
        self._weather = deepcopy(state.get("weather", {}))
        self._holiday_effects = {
            str(key): [tuple(row) for row in rows]
            for key, rows in state.get("holiday_effects", {}).items()
        }
        self._concert_effects = {
            str(key): [tuple(row) for row in rows]
            for key, rows in state.get("concert_effects", {}).items()
        }
