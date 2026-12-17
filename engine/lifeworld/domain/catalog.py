"""Cross-application catalog identities, offers, and eligibility facts."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from typing import Any

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class CatalogSystem(BaseSystem):
    name = "catalog"
    business_records = (
        BusinessRecordContract(
            "catalog.offer",
            "offer_id",
            (
                scalar_field("available", "scalar.boolean"),
                scalar_field("offer_id", "scalar.identifier"),
                scalar_field("product_ref", "scalar.identifier"),
                scalar_field("provider_ref", "scalar.identifier"),
                scalar_field("sku_ref", "scalar.identifier"),
            ),
            STATELESS_LIFECYCLE,
            (BusinessProjection(
                "catalog.offer.search",
                "offers[]",
                ("available", "offer_id", "product_ref", "provider_ref", "sku_ref"),
            ),),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.products: dict[str, dict[str, Any]] = {}
        self.skus: dict[str, dict[str, Any]] = {}
        self.offers: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "CatalogOfferRegistered",
            self._on_registered,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "CatalogOfferAvailabilityChanged",
            self._on_availability,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("catalog.offer.register", self._plan_register)
        registry.register_command(
            "catalog.offer.availability.set", self._plan_availability
        )
        registry.register_query("catalog.offer.read", self._query_read)
        registry.register_query("catalog.offer.search", self._query_search)
        registry.register_query("catalog.product.read", self._query_product_read)
        registry.register_query("catalog.product.search", self._query_product_search)
        registry.register_query("catalog.sku.read", self._query_sku_read)

    def add_product(
        self,
        product_id: str,
        name: str,
        category: str,
        *,
        brand: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self.products[product_id] = {
            "product_id": product_id,
            "name": name,
            "category": category,
            "brand": brand,
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }

    def add_sku(
        self,
        sku_id: str,
        product_ref: str,
        *,
        name: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> None:
        if product_ref not in self.products:
            raise ValueError(f"unknown catalog product: {product_ref}")
        self.skus[sku_id] = {
            "sku_id": sku_id,
            "product_ref": product_ref,
            "name": name or self.products[product_ref]["name"],
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }

    def add(
        self,
        offer_id: str,
        provider_ref: str,
        name: str,
        category: str,
        *,
        price: float = 0.0,
        currency: str = "CNY",
        area: str = "",
        valid_from: str = "",
        valid_until: str = "",
        attributes: dict[str, Any] | None = None,
        product_ref: str = "",
        sku_ref: str = "",
        channel: str = "",
        available: bool = True,
    ) -> None:
        valid_from = str(valid_from).strip()
        valid_until = str(valid_until).strip()
        self._validity_window(valid_from, valid_until)
        self.offers[offer_id] = {
            "offer_id": offer_id,
            "provider_ref": provider_ref,
            "name": name,
            "category": category,
            "price": round(float(price), 2),
            "currency": currency,
            "area": area,
            "valid_from": valid_from,
            "valid_until": valid_until,
            "product_ref": product_ref,
            "sku_ref": sku_ref,
            "channel": channel,
            "attributes": deepcopy(attributes or {}),
            "available": bool(available),
        }

    def _validity_window(
        self, valid_from: str, valid_until: str
    ) -> tuple[datetime | None, datetime | None]:
        start = (
            self.ctx.clock.parse_datetime(valid_from, label="catalog.valid_from")
            if valid_from
            else None
        )
        end = (
            self.ctx.clock.parse_datetime(valid_until, label="catalog.valid_until")
            if valid_until
            else None
        )
        if start is not None and end is not None and end <= start:
            raise ValueError("catalog.valid_until must be after catalog.valid_from")
        return start, end

    def active(self, offer):
        if not offer["available"]:
            return False
        now = self.ctx.clock.now()
        start, end = self._validity_window(offer["valid_from"], offer["valid_until"])
        if start is not None and now < start:
            return False
        if end is not None and now >= end:
            return False
        return True

    def _plan_register(self, command):
        payload = command.payload
        required = ("offer_id", "provider_ref", "name", "category")
        if any(not str(payload.get(key, "")).strip() for key in required):
            raise CommandRejected("invalid_catalog_offer", "offer identity required")
        try:
            self._validity_window(
                str(payload.get("valid_from", "")).strip(),
                str(payload.get("valid_until", "")).strip(),
            )
        except ValueError as exc:
            raise CommandRejected("invalid_catalog_offer", str(exc)) from exc
        return CommandPlan(
            {"offer_id": payload["offer_id"]},
            (
                Event(
                    "CatalogOfferRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"offer:{payload['offer_id']}",),
        )

    def _plan_availability(self, command):
        offer_id = str(command.payload.get("offer_id", ""))
        if offer_id not in self.offers:
            raise CommandRejected("offer_not_found", "catalog offer not found")
        return CommandPlan(
            {
                "offer_id": offer_id,
                "available": bool(command.payload.get("available", True)),
            },
            (
                Event(
                    "CatalogOfferAvailabilityChanged",
                    {
                        "offer_id": offer_id,
                        "available": bool(command.payload.get("available", True)),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"offer:{offer_id}",),
        )

    def _on_registered(self, event):
        payload = event.payload
        self.add(
            str(payload["offer_id"]),
            str(payload["provider_ref"]),
            str(payload["name"]),
            str(payload["category"]),
            price=float(payload.get("price", 0)),
            currency=str(payload.get("currency", "CNY")),
            area=str(payload.get("area", "")),
            valid_from=str(payload.get("valid_from", "")),
            valid_until=str(payload.get("valid_until", "")),
            attributes=dict(payload.get("attributes") or {}),
            product_ref=str(payload.get("product_ref", "")),
            sku_ref=str(payload.get("sku_ref", "")),
            channel=str(payload.get("channel", "")),
            available=bool(payload.get("available", True)),
        )

    def _on_availability(self, event):
        offer_id = event.payload["offer_id"]
        self.offers[offer_id] = {**self.offers[offer_id], "available": bool(event.payload["available"])}

    def _present(self, offer):
        value = {**deepcopy(offer), "active": self.active(offer)}
        list_price = float(value.get("price", 0))
        value["list_price"] = list_price
        market = (
            self.ctx.get_system("market") if self.ctx.has_system("market") else None
        )
        state = (
            market.get_market_state(value.get("area", ""), value.get("category", ""))
            if market is not None
            else None
        )
        if state and float(state.get("base_price", 0)) > 0 and list_price > 0:
            multiplier = float(state["current_price"]) / float(state["base_price"])
            value["price"] = round(list_price * multiplier, 2)
        return value

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        offer = self.offers.get(str(payload.get("offer_id", "")))
        return {"offer": self._present(offer) if offer else None}

    def _offer_matches_query(self, offer: dict[str, Any], query: str) -> bool:
        if not query:
            return True
        product = self.products.get(str(offer.get("product_ref", "")), {})
        sku = self.skus.get(str(offer.get("sku_ref", "")), {})
        searchable = (
            offer.get("name", ""),
            offer.get("category", ""),
            offer.get("attributes") or {},
            product.get("name", ""),
            product.get("category", ""),
            product.get("brand", ""),
            product.get("attributes") or {},
            sku.get("name", ""),
            sku.get("attributes") or {},
        )
        return query in str(searchable).lower()

    def _query_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        query = str(payload.get("query", "")).lower()
        keywords = [
            str(item).lower()
            for item in payload.get("keywords", [])
            if str(item).strip()
        ]
        search_terms = list(
            dict.fromkeys([term for term in (query, *keywords) if term])
        )
        category = str(payload.get("category", ""))
        area = str(payload.get("area", ""))
        provider_ref = str(payload.get("provider_ref", ""))
        channel = str(payload.get("channel", ""))
        product_ref = str(payload.get("product_ref", ""))
        authorized_channel = str(constraints.get("channel", ""))
        if authorized_channel:
            channel = authorized_channel
        authorized_provider = str(constraints.get("provider_ref", ""))
        provider_ref = authorized_provider or provider_ref
        return {
            "offers": [
                self._present(offer)
                for offer in self.offers.values()
                if self.active(offer)
                and (
                    not search_terms
                    or any(
                        self._offer_matches_query(offer, term) for term in search_terms
                    )
                )
                and (not category or offer["category"] == category)
                and (not area or offer["area"] in {"", area})
                and (not provider_ref or offer["provider_ref"] == provider_ref)
                and (not channel or offer.get("channel") == channel)
                and (not product_ref or offer.get("product_ref") == product_ref)
            ]
        }

    def _query_product_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        product = self.products.get(str(payload.get("product_id", "")))
        return {"product": deepcopy(product) if product else None}

    def _query_product_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        query = str(payload.get("query", "")).lower()
        category = str(payload.get("category", ""))
        return {
            "products": [
                deepcopy(product)
                for product in self.products.values()
                if product.get("active", True)
                and (not category or product["category"] == category)
                and (
                    not query
                    or query in product["name"].lower()
                    or query in product.get("brand", "").lower()
                    or query in str(product.get("attributes") or {}).lower()
                )
            ]
        }

    def _query_sku_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        sku = self.skus.get(str(payload.get("sku_id", "")))
        return {"sku": deepcopy(sku) if sku else None}



    def snapshot(self):
        return {
            "products": deepcopy(self.products),
            "skus": deepcopy(self.skus),
            "offers": deepcopy(self.offers),
        }

    def restore(self, state):
        self.products = deepcopy(state.get("products", {}))
        self.skus = deepcopy(state.get("skus", {}))
        self.offers = deepcopy(state.get("offers", {}))
