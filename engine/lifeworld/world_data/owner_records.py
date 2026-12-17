"""Materialize owner-package records through explicit Kernel domain boundaries."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..apps.package_schema import AppPackageError
from ..core.producers import producer_system_for_source
from ..kernel import CommandEnvelope

_LAYER_ID = re.compile(
    r"^(pack|organization|persona):"
    r"([a-z0-9][a-z0-9._-]*)@([A-Za-z0-9][A-Za-z0-9._-]*)$"
)
_LAYER_CONTRACTS = {
    "base_pack": ("pack", "world-data-pack"),
    "organization_package": ("organization", "organization-package"),
    "persona_overlay": ("persona", "persona-package"),
}


@dataclass(frozen=True)
class OwnerRecordLayer:
    """Validated provenance for one immutable content layer."""

    layer_id: str
    layer_kind: str
    command_source: str

    @classmethod
    def parse(cls, *, layer_id: str, layer_kind: str) -> OwnerRecordLayer:
        if type(layer_id) is not str or not layer_id or layer_id != layer_id.strip():
            raise AppPackageError("owner records require an exact layer_id string")
        if type(layer_kind) is not str or not layer_kind:
            raise AppPackageError("owner records require an exact layer_kind string")
        if layer_kind not in _LAYER_CONTRACTS:
            raise AppPackageError(
                f"owner records reject unsupported layer kind {layer_kind!r}"
            )
        match = _LAYER_ID.fullmatch(layer_id)
        expected_prefix, source_kind = _LAYER_CONTRACTS[layer_kind]
        if match is None or match.group(1) != expected_prefix:
            raise AppPackageError(
                f"{layer_kind} owner records require layer_id "
                f"{expected_prefix}:<package-id>@<version>"
            )
        _prefix, package_id, version = match.groups()
        command_source = f"system:{source_kind}.{package_id}.{version}"
        try:
            producer_system_for_source(command_source)
        except (TypeError, ValueError) as exc:
            raise AppPackageError(
                f"{layer_id}: invalid owner-package command source"
            ) from exc
        return cls(layer_id, layer_kind, command_source)


_COLLECTIONS = {
    "environment_conditions",
    "business_calendars",
    "places",
    "roads",
    "organizations",
    "storefronts",
    "supply_links",
    "capacities",
    "inventory",
    "couriers",
    "locations",
    "identities",
    "credentials",
    "authority_grants",
    "relationships",
    "network_layers",
    "network_nodes",
    "network_edges",
    "resources",
    "resource_accounts",
    "institutions",
    "commitments",
    "information_sources",
    "observations",
    "policies",
    "workers",
    "employment",
    "assets",
    "products",
    "skus",
    "catalog_offers",
    "reviews",
    "markets",
    "supply_work_orders",
    "messages",
    "operating_signal_bindings",
}


def _rows(value: dict[str, Any], name: str) -> list[dict[str, Any]]:
    rows = value.get(name, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise AppPackageError(f"owner_records.{name} must be a list of objects")
    return [dict(row) for row in rows]


def _execute(
    world,
    kind: str,
    payload: dict[str, Any],
    actor_ref: str,
    ref: str,
    *,
    layer: OwnerRecordLayer,
):
    result = world.kernel.execute_batch(
        (
            CommandEnvelope(
                kind,
                payload,
                actor_ref=actor_ref,
                source=layer.command_source,
                aggregate_ref=ref,
            ),
        )
    )
    if not result.ok:
        raise AppPackageError(
            f"{layer.layer_id} owner contribution {kind} was rejected: "
            f"{result.error_code}: {result.result.get('message', '')}"
        )
    return result


def apply_owner_records(
    world,
    value: dict[str, Any] | None,
    *,
    layer_id: str,
    layer_kind: str,
) -> None:
    """Install records owned by one resolved content layer before time starts."""

    layer = OwnerRecordLayer.parse(layer_id=layer_id, layer_kind=layer_kind)
    if value is None:
        return
    if not isinstance(value, dict):
        raise AppPackageError("owner records must be an object")
    if not value:
        return
    unknown = set(value) - _COLLECTIONS
    if unknown:
        raise AppPackageError(f"unknown owner record collections: {sorted(unknown)}")

    for row in _rows(value, "business_calendars"):
        try:
            world.get_system("temporal").add_calendar(**row)
        except (TypeError, ValueError) as exc:
            raise AppPackageError(f"invalid business calendar: {exc}") from exc

    spatial = world.get_system("spatial")
    mobility = world.get_system("mobility")
    organizations = world.get_system("organizations")
    capacity = world.get_system("capacity")
    inventory = world.get_system("inventory")
    dispatch = world.get_system("dispatch")

    for row in _rows(value, "places"):
        spatial.define_place(
            str(row["place_id"]),
            str(row["name"]),
            str(row.get("city", "")),
            kind=str(row.get("kind", "area")),
            latitude=row.get("latitude"),
            longitude=row.get("longitude"),
            attributes=dict(row.get("attributes") or {}),
        )
    for row in _rows(value, "environment_conditions"):
        area_id = str(row["area_id"])
        if area_id not in spatial.places:
            raise AppPackageError(
                f"environment condition references unknown place {area_id!r}"
            )
        environment = world.get_system("environment")
        environment.define_area(area_id, str(row["weather"]))
        environment.conditions[area_id].update(dict(row))

    for row in _rows(value, "roads"):
        mobility.connect(
            str(row["origin"]),
            str(row["destination"]),
            float(row["distance_km"]),
            speed_limit_kmh=float(row.get("speed_limit_kmh", 45)),
            modes=list(row.get("modes") or mobility.vehicle_profiles),
            road_kind=str(row.get("road_kind", "urban")),
        )
        spatial.set_distance(
            str(row["origin"]),
            str(row["destination"]),
            float(row["distance_km"]),
        )
    for row in _rows(value, "storefronts"):
        organizations.install_storefront(row)
    for row in _rows(value, "supply_links"):
        organizations.install_supply_link(row)
    for row in _rows(value, "organizations"):
        organizations.add(
            str(row["organization_id"]),
            str(row["name"]),
            str(row["kind"]),
            place_id=str(row.get("place_id", "")),
            opening_hours=dict(row.get("opening_hours", {"default": [[0, 24]]})),
            attributes=dict(row.get("attributes") or {}),
            parent_ref=str(row.get("parent_ref", "")),
            operator_ref=str(row.get("operator_ref", row["organization_id"])),
            brand_ref=str(row.get("brand_ref", "")),
            capacity_bindings=dict(row.get("capacity_bindings", {})),
        )
    for row in _rows(value, "capacities"):
        capacity.add_resource(
            str(row["resource_id"]),
            str(row["owner_ref"]),
            str(row["kind"]),
            int(row["capacity"]),
            service_minutes=int(row.get("service_minutes", 15)),
        )
    for row in _rows(value, "inventory"):
        inventory.define_item(
            str(row["item_id"]),
            str(row.get("item_type", "product")),
            int(row["total"]),
            area=str(row.get("area", "")),
            category=str(row.get("category", "")),
            available=(
                int(row["available"]) if row.get("available") is not None else None
            ),
            sku_ref=str(row.get("sku_ref", "")),
            facility_ref=str(row.get("facility_ref", "")),
            unit=str(row.get("unit", "unit")),
            attributes=dict(row.get("attributes") or {}),
            low_stock_threshold=row.get("low_stock_threshold", 0),
            public_listing=row.get("public_listing", False),
        )
    for row in _rows(value, "couriers"):
        dispatch.add_courier(
            str(row["courier_id"]),
            str(row["name"]),
            str(row["place_id"]),
            vehicle_mode=str(row.get("vehicle_mode", "ebike")),
            shift_start_hour=int(row.get("shift_start_hour", 0)),
            shift_end_hour=int(row.get("shift_end_hour", 24)),
        )
    for row in _rows(value, "locations"):
        spatial.locate_entity(str(row["entity_ref"]), str(row["place_id"]))

    identity = world.get_system("identity")
    for row in _rows(value, "identities"):
        attributes = dict(row.get("attributes") or {})
        identity.add_subject(
            str(row["subject_id"]),
            str(row["name"]),
            str(row.get("kind", "person")),
            **attributes,
        )
    for row in _rows(value, "credentials"):
        identity.issue_credential(
            str(row["credential_id"]),
            str(row["subject_id"]),
            str(row["kind"]),
            str(row.get("issuer_ref", "")),
            str(row.get("valid_from", "")),
            str(row.get("expires_at", "")),
            dict(row.get("attributes") or {}),
        )

    authority = world.get_system("authority")
    for row in _rows(value, "authority_grants"):
        authority.grant(
            str(row["grant_id"]),
            str(row["principal_ref"]),
            str(row["delegate_ref"]),
            str(row["permission"]),
            str(row.get("resource_ref", "*")),
            str(row.get("expires_at", "")),
            dict(row.get("constraints") or {}),
        )

    relationships = world.get_system("relationships")
    networks = world.get_system("networks")
    for row in _rows(value, "relationships"):
        relationships.add(
            str(row["relationship_id"]),
            str(row["subject_ref"]),
            str(row["related_ref"]),
            str(row["kind"]),
            since=str(row.get("since", "")),
            attributes=dict(row.get("attributes") or {}),
        )

        networks.add_relationship_link(
            str(row["relationship_id"]),
            str(row["subject_ref"]),
            str(row["related_ref"]),
            str(row["kind"]),
            attributes=dict(row.get("attributes") or {}),
        )

    for row in _rows(value, "network_layers"):
        networks.define_layer(
            str(row["layer_id"]),
            str(row["kind"]),
            propagation_speed=float(row.get("propagation_speed", 1.0)),
            default_capacity=float(row.get("default_capacity", 1.0)),
            attributes=dict(row.get("attributes") or {}),
        )
    for row in _rows(value, "network_nodes"):
        networks.add_node(
            str(row["node_id"]),
            str(row.get("kind", "entity")),
            dict(row.get("attributes") or {}),
        )
    for row in _rows(value, "network_edges"):
        networks.connect(
            str(row["edge_id"]),
            str(row["layer_id"]),
            str(row["origin_ref"]),
            str(row["destination_ref"]),
            directed=bool(row.get("directed", False)),
            distance=float(row.get("distance", 1.0)),
            capacity=(
                float(row["capacity"]) if row.get("capacity") is not None else None
            ),
            reliability=float(row.get("reliability", 1.0)),
            attributes=dict(row.get("attributes") or {}),
        )

    resources = world.get_system("resources")
    for row in _rows(value, "resources"):
        resources.define(
            str(row["resource_id"]),
            str(row["owner_ref"]),
            str(row["kind"]),
            str(row.get("unit", "unit")),
            allow_negative=bool(row.get("allow_negative", False)),
            attributes=dict(row.get("attributes") or {}),
        )
    for row in _rows(value, "resource_accounts"):
        resources.open_account(
            str(row["resource_id"]),
            str(row["holder_ref"]),
            int(row.get("balance", 0)),
        )

    institutions = world.get_system("institutions")
    for row in _rows(value, "institutions"):
        institutions.add(
            str(row["institution_id"]),
            str(row["name"]),
            str(row["kind"]),
            place_id=str(row.get("place_id", "")),
            regions=list(row.get("regions") or []),
            opening_hours=dict(row.get("opening_hours", {"default": [[0, 24]]})),
            services=dict(row.get("services") or {}),
            policies=dict(row.get("policies") or {}),
            quality=float(row.get("quality", 0.95)),
            operator_refs=list(row.get("operator_refs") or []),
        )

    for row in _rows(value, "commitments"):
        actor_ref = str(row.get("actor_ref") or row.get("participants", [""])[0])
        commitment_id = str(row["commitment_id"])
        payload = dict(row)
        payload.pop("actor_ref", None)
        _execute(
            world,
            "commitment.create",
            payload,
            actor_ref,
            f"commitment:{commitment_id}",
            layer=layer,
        )

    information = world.get_system("information")
    for row in _rows(value, "information_sources"):
        information.add_source(
            str(row["source_id"]),
            str(row["name"]),
            str(row.get("kind", "publisher")),
            authority=float(row.get("authority", 0.5)),
            scope=list(row.get("scope") or []),
        )
    for row in _rows(value, "observations"):
        information.add_observation(
            str(row["observation_id"]),
            str(row["source_ref"]),
            str(row["topic"]),
            dict(row.get("payload") or {}),
            area=str(row.get("area", "")),
            valid_until_sec=(
                int(row["valid_until_sec"])
                if row.get("valid_until_sec") is not None
                else None
            ),
        )

    policy = world.get_system("policy")
    for row in _rows(value, "policies"):
        policy.add(
            str(row["policy_id"]),
            str(row["name"]),
            str(row["kind"]),
            str(row.get("jurisdiction", "*")),
            str(row.get("effective_from", "")),
            str(row.get("effective_until", "")),
            dict(row.get("rules") or {}),
            str(row.get("source_ref", "")),
            int(row.get("version", 1)),
        )

    workforce = world.get_system("workforce")
    for row in _rows(value, "employment"):
        workforce.add_employment(
            employment_id=str(row["employment_id"]),
            worker_ref=str(row["worker_ref"]),
            organization_ref=str(row["organization_ref"]),
            role=str(row["role"]),
            status=str(row["status"]),
            place_id=str(row.get("place_id", "")),
            start_date=str(row.get("start_date", "")),
            end_date=str(row.get("end_date", "")),
            employment_type=str(row.get("employment_type", "")),
            attributes=dict(row.get("attributes") or {}),
        )

    for row in _rows(value, "workers"):
        workforce.add_worker(
            worker_id=str(row["worker_id"]),
            name=str(row["name"]),
            organization_ref=str(row.get("organization_ref", "")),
            skills=list(row.get("skills") or []),
            place_id=str(row.get("place_id", "")),
            shift_start_hour=int(row.get("shift_start_hour", 8)),
            shift_end_hour=int(row.get("shift_end_hour", 18)),
            occupation=str(row.get("occupation", "")),
            credentials=list(row.get("credentials") or []),
            service_areas=list(row.get("service_areas") or []),
            employment_ref=str(row.get("employment_ref", "")),
            hourly_rate=float(row.get("hourly_rate", 0)),
            currency=str(row.get("currency", "CNY")),
            attributes=dict(row.get("attributes") or {}),
            active=bool(row.get("active", True)),
        )

    assets = world.get_system("assets")
    for row in _rows(value, "assets"):
        assets.add(
            str(row["asset_id"]),
            str(row["owner_ref"]),
            str(row["kind"]),
            str(row["name"]),
            str(row.get("place_id", "")),
            str(row.get("condition", "good")),
            dict(row.get("attributes") or {}),
        )

    catalog = world.get_system("catalog")
    for row in _rows(value, "products"):
        catalog.add_product(
            str(row["product_id"]),
            str(row["name"]),
            str(row["category"]),
            brand=str(row.get("brand", "")),
            attributes=dict(row.get("attributes") or {}),
        )
    for row in _rows(value, "skus"):
        catalog.add_sku(
            str(row["sku_id"]),
            str(row["product_ref"]),
            name=str(row.get("name", "")),
            attributes=dict(row.get("attributes") or {}),
        )
    for row in _rows(value, "catalog_offers"):
        catalog.add(
            str(row["offer_id"]),
            str(row["provider_ref"]),
            str(row["name"]),
            str(row["category"]),
            price=float(row.get("price", 0)),
            currency=str(row.get("currency", "CNY")),
            area=str(row.get("area", "")),
            valid_from=str(row.get("valid_from", "")),
            valid_until=str(row.get("valid_until", "")),
            attributes=dict(row.get("attributes") or {}),
            product_ref=str(row.get("product_ref", "")),
            sku_ref=str(row.get("sku_ref", "")),
            channel=str(row.get("channel", "")),
            available=bool(row.get("available", True)),
        )

    reputation = world.get_system("reputation")
    for row in _rows(value, "reviews"):
        reputation.add_review(
            str(row["review_id"]),
            str(row["entity_ref"]),
            str(row["author_ref"]),
            float(row["rating"]),
            str(row["content"]),
            kind=str(row.get("kind", "review")),
            verified=bool(row.get("verified", False)),
            attributes=dict(row.get("attributes") or {}),
        )

    market = world.get_system("market")
    for row in _rows(value, "markets"):
        market.define_market(
            str(row["area"]),
            str(row["category"]),
            float(row["base_price"]),
            int(row.get("supply", 1)),
            int(row.get("demand", 1)),
            float(row.get("elasticity", 0.4)),
            inventory_shortage_supply_multiplier=row.get(
                "inventory_shortage_supply_multiplier", 1.0
            ),
        )

    for row in _rows(value, "supply_work_orders"):
        work_order_id = str(row["work_order_id"])
        actor_ref = str(row["owner_ref"])
        payload = dict(row)
        payload.pop("owner_ref", None)
        _execute(
            world,
            "supply.work_order.create",
            payload,
            actor_ref,
            f"supply-work:{work_order_id}",
            layer=layer,
        )

    for row in _rows(value, "messages"):
        actor_ref = str(row["sender_ref"])
        payload = dict(row)
        payload.pop("sender_ref", None)
        _execute(
            world,
            "communication.message.send",
            payload,
            actor_ref,
            f"message:{row.get('message_id', '')}",
            layer=layer,
        )

    for row in _rows(value, "operating_signal_bindings"):
        consumer = row.get("consumer") or {}
        if consumer.get("kind") != "actor_policy":
            raise AppPackageError(
                "owner_records.operating_signal_bindings currently "
                "requires consumer.kind=actor_policy; other consumers must "
                "register a concrete runtime host before package loading"
            )
        try:
            world.actor_runtime.install_signal_binding(row)
        except (TypeError, ValueError, KeyError) as exc:
            raise AppPackageError(
                f"invalid operating signal binding "
                f"{row.get('binding_id', '<unknown>')}: {exc}"
            ) from exc
