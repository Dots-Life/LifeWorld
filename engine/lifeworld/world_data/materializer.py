"""Materialize a resolved world data plan through canonical System boundaries."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..apps.package_schema import AppPackageError
from .owner_records import OwnerRecordLayer, apply_owner_records
from .packs import resolve_world_data_pack
from .schema import (
    COLLECTION_SCHEMAS,
    ENGINE_VERSION,
    WORLD_DATA_BUILD_MANIFEST_SCHEMA_ID,
    content_digest,
    record_key,
)

_SIMPLE_STATE: dict[str, tuple[str, str]] = {
    "environment_conditions": ("environment", "conditions"),
    "business_calendars": ("temporal", "calendars"),
    "places": ("spatial", "places"),
    "organizations": ("organizations", "organizations"),
    "storefronts": ("organizations", "storefronts"),
    "supply_links": ("organizations", "supply_links"),
    "capacities": ("capacity", "resources"),
    "couriers": ("dispatch", "couriers"),
    "identities": ("identity", "subjects"),
    "credentials": ("identity", "credentials"),
    "authority_grants": ("authority", "grants"),
    "relationships": ("relationships", "relationships"),
    "network_layers": ("networks", "layers"),
    "network_nodes": ("networks", "nodes"),
    "network_edges": ("networks", "edges"),
    "resources": ("resources", "definitions"),
    "institutions": ("institutions", "institutions"),
    "commitments": ("commitments", "commitments"),
    "information_sources": ("information", "sources"),
    "observations": ("information", "observations"),
    "policies": ("policy", "policies"),
    "workers": ("workforce", "workers"),
    "assets": ("assets", "assets"),
    "products": ("catalog", "products"),
    "skus": ("catalog", "skus"),
    "catalog_offers": ("catalog", "offers"),
    "reviews": ("reputation", "reviews"),
    "supply_work_orders": ("supply_chain", "work_orders"),
    "messages": ("communication", "messages"),
}


def _deep_merge(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(left)
    for key, value in right.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def _simple_key(collection: str, data: dict[str, Any]) -> str:
    return str(data[COLLECTION_SCHEMAS[collection].key_fields[0]])


def _read_record(world, collection: str, data: dict[str, Any]) -> dict[str, Any] | None:
    if collection in _SIMPLE_STATE:
        system_name, attribute = _SIMPLE_STATE[collection]
        values = getattr(world.get_system(system_name), attribute)
        value = values.get(_simple_key(collection, data))
        return deepcopy(value) if value is not None else None
    if collection == "inventory":
        value = world.get_system("inventory").items.get(str(data["item_id"]))
        if value is None:
            return None
        return {
            "item_id": str(data["item_id"]),
            "item_type": value.get("type", "product"),
            "total": int(value.get("total", 0)),
            "available": int(value.get("available", 0)),
            "area": value.get("area", ""),
            "category": value.get("category", ""),
            "sku_ref": value.get("sku_ref", ""),
            "facility_ref": value.get("facility_ref", ""),
            "unit": value.get("unit", "unit"),
            "attributes": deepcopy(value.get("attributes") or {}),
        }
    if collection == "locations":
        place_id = world.get_system("spatial").entity_locations.get(
            str(data["entity_ref"])
        )
        return (
            {"entity_ref": str(data["entity_ref"]), "place_id": place_id}
            if place_id is not None
            else None
        )
    if collection == "resource_accounts":
        resources = world.get_system("resources")
        value = resources.accounts.get(
            resources.account_ref(str(data["resource_id"]), str(data["holder_ref"]))
        )
        return deepcopy(value) if value is not None else None
    if collection == "markets":
        value = (
            world.get_system("market")
            .market.get(str(data["area"]), {})
            .get(str(data["category"]))
        )
        if value is None:
            return None
        return {
            "area": str(data["area"]),
            "category": str(data["category"]),
            **deepcopy(value),
        }
    if collection == "roads":
        origin, destination = sorted((str(data["origin"]), str(data["destination"])))
        edge = world.get_system("networks").edges.get(f"road:{origin}|{destination}")
        if edge is None:
            return None
        attributes = edge.get("attributes") or {}
        return {
            "origin": edge["origin_ref"],
            "destination": edge["destination_ref"],
            "distance_km": float(edge["distance"]),
            "speed_limit_kmh": float(attributes.get("speed_limit_kmh", 45)),
            "modes": list(attributes.get("modes") or []),
            "road_kind": str(attributes.get("road_kind", "urban")),
        }
    return None


def _delete_record(world, collection: str, data: dict[str, Any]) -> None:
    if not COLLECTION_SCHEMAS[collection].pack_allowed:
        raise AppPackageError(
            f"runtime scenario collection {collection} cannot be masked or replaced"
        )
    if collection in _SIMPLE_STATE:
        system_name, attribute = _SIMPLE_STATE[collection]
        if collection == "policies":
            world.get_system("policy").revisions.pop(
                _simple_key(collection, data), None
            )
        getattr(world.get_system(system_name), attribute).pop(
            _simple_key(collection, data), None
        )
        return
    if collection == "inventory":
        world.get_system("inventory").items.pop(str(data["item_id"]), None)
        return
    if collection == "locations":
        world.get_system("spatial").entity_locations.pop(str(data["entity_ref"]), None)
        return
    if collection == "resource_accounts":
        resources = world.get_system("resources")
        resources.accounts.pop(
            resources.account_ref(str(data["resource_id"]), str(data["holder_ref"])),
            None,
        )
        return
    if collection == "markets":
        market = world.get_system("market")
        area, category = str(data["area"]), str(data["category"])
        market.market.get(area, {}).pop(category, None)
        market._last_price.pop((area, category), None)
        return
    if collection == "roads":
        spatial = world.get_system("spatial")
        networks = world.get_system("networks")
        origin, destination = sorted((str(data["origin"]), str(data["destination"])))
        networks.edges.pop(f"road:{origin}|{destination}", None)
        spatial.distances.pop(spatial._key(origin, destination), None)
        return
    raise AppPackageError(f"collection {collection} does not support mask")


def _apply_layer(
    world,
    *,
    layer_id: str,
    layer_kind: str,
    operations: list[dict[str, Any]],
) -> dict[str, Any]:
    OwnerRecordLayer.parse(layer_id=layer_id, layer_kind=layer_kind)
    registry = world.get_system("world_data")
    if registry.build_manifest.get("status") == "frozen":
        raise AppPackageError("world data cannot be changed after assembly")
    changes = []
    for operation in operations:
        verb = str(operation["operation"])
        collection = str(operation["collection"])
        data = deepcopy(operation["data"])
        key = record_key(collection, data)
        current = _read_record(world, collection, data)
        exists = current is not None
        effective = verb
        if effective == "add" and exists:
            raise AppPackageError(f"{layer_id}: add collision for {collection}:{key}")
        if effective in {"patch", "replace", "mask"}:
            if (
                layer_kind == "organization_package"
                and registry._record_origins.get((collection, key)) != layer_id
            ):
                raise AppPackageError(
                    f"{layer_id}: cannot {effective} another package's {collection}:{key}"
                )
            if current is None:
                raise AppPackageError(
                    f"{layer_id}: {effective} target does not exist: {collection}:{key}"
                )
            expected = str(operation.get("expected_digest", ""))
            if expected != content_digest(current):
                raise AppPackageError(
                    f"{layer_id}: expected_digest mismatch for {collection}:{key}"
                )
        if effective == "patch":
            data = _deep_merge(current or {}, data)
        if effective == "mask":
            _delete_record(world, collection, data)
            result_digest = ""
        else:
            if (
                effective == "replace"
                and not COLLECTION_SCHEMAS[collection].pack_allowed
            ):
                raise AppPackageError(
                    f"runtime scenario collection {collection} only supports add"
                )
            apply_owner_records(
                world,
                {collection: [data]},
                layer_id=layer_id,
                layer_kind=layer_kind,
            )
            materialized = _read_record(world, collection, data) or data
            result_digest = content_digest(materialized)
        if effective == "add":
            registry._record_origins[(collection, key)] = layer_id
        elif effective == "mask":
            registry._record_origins.pop((collection, key), None)
        registry.observe_operation(
            layer_id=layer_id,
            layer_kind=layer_kind,
            operation=effective,
            collection=collection,
            key=key,
            provenance=operation["provenance"],
            input_digest=content_digest(operation["data"]),
            result_digest=result_digest,
            retain_record=layer_kind != "base_pack",
        )
        changes.append({"collection": collection, "key": key, "operation": effective})
    return {
        "layer_id": layer_id,
        "layer_kind": layer_kind,
        "operation_count": len(changes),
        "content_digest": content_digest(operations),
    }


def _validate_references(world) -> None:
    from ..core.business_time import DEFAULT_CALENDAR_ID
    from ..domain.business_hours import opening_schedule

    for owner, container in (
        ("organizations", "organizations"),
        ("institutions", "institutions"),
    ):
        for key, record in getattr(world.get_system(owner), container).items():
            hours = record["opening_hours"]
            ref = hours.get("calendar_ref", DEFAULT_CALENDAR_ID)
            if (
                ref != DEFAULT_CALENDAR_ID
                and ref not in world.get_system("temporal").calendars
            ):
                raise AppPackageError(
                    f"{owner} {key} references unknown business calendar {ref!r}"
                )
            try:
                opening_schedule(world.ctx, hours)
            except (ValueError, TypeError) as exc:
                raise AppPackageError(
                    f"{owner} {key} has invalid opening schedule: {exc}"
                ) from exc

    catalog = world.get_system("catalog")
    inventory = world.get_system("inventory")
    organizations = world.get_system("organizations").organizations
    spatial = world.get_system("spatial").places
    for sku_id, sku in catalog.skus.items():
        if sku.get("product_ref") not in catalog.products:
            raise AppPackageError(
                f"catalog SKU {sku_id} references unknown product {sku.get('product_ref')}"
            )
    for offer_id, offer in catalog.offers.items():
        product_ref = str(offer.get("product_ref", ""))
        sku_ref = str(offer.get("sku_ref", ""))
        inventory_ref = str((offer.get("attributes") or {}).get("inventory_ref", ""))
        if product_ref and product_ref not in catalog.products:
            raise AppPackageError(
                f"offer {offer_id} references unknown product {product_ref}"
            )
        if sku_ref and sku_ref not in catalog.skus:
            raise AppPackageError(f"offer {offer_id} references unknown SKU {sku_ref}")
        if inventory_ref and inventory_ref not in inventory.items:
            raise AppPackageError(
                f"offer {offer_id} references unknown inventory {inventory_ref}"
            )
    for item_id, item in inventory.items.items():
        if item.get("sku_ref") and item["sku_ref"] not in catalog.skus:
            raise AppPackageError(
                f"inventory {item_id} references unknown SKU {item['sku_ref']}"
            )
    for worker_id, worker in world.get_system("workforce").workers.items():
        if (
            worker.get("organization_ref")
            and worker["organization_ref"] not in organizations
        ):
            raise AppPackageError(
                f"worker {worker_id} references unknown organization "
                f"{worker['organization_ref']}"
            )
        if worker.get("place_id") and worker["place_id"] not in spatial:
            raise AppPackageError(
                f"worker {worker_id} references unknown place {worker['place_id']}"
            )

    def require(
        owner: str,
        field: str,
        reference: str,
        known: dict[str, Any] | set[str],
        target_kind: str,
    ) -> None:
        if reference and reference not in known:
            raise AppPackageError(
                f"{owner}.{field} references unknown {target_kind} {reference!r}"
            )

    for organization_id, organization in organizations.items():
        for field in ("parent_ref", "operator_ref", "brand_ref"):
            require(
                f"organization {organization_id}",
                field,
                str(organization.get(field, "")),
                organizations,
                "organization",
            )
        visited = {organization_id}
        parent = organization.get("parent_ref", "")
        while parent:
            if parent in visited:
                raise AppPackageError(
                    f"cyclic organization hierarchy: {organization_id}"
                )
            visited.add(parent)
            parent = organizations.get(parent, {}).get("parent_ref", "")
        require(
            f"organization {organization_id}",
            "place_id",
            str(organization.get("place_id", "")),
            spatial,
            "place",
        )
        if str(organization.get("kind", "")) == "home_service":
            service_catalog = (organization.get("attributes") or {}).get(
                "service_catalog"
            )
            if type(service_catalog) is not dict or not service_catalog:
                raise AppPackageError(
                    f"home-service organization {organization_id} requires a "
                    "non-empty attributes.service_catalog"
                )

    institutions = world.get_system("institutions").institutions
    for institution_id, institution in institutions.items():
        require(
            f"institution {institution_id}",
            "place_id",
            str(institution.get("place_id", "")),
            spatial,
            "place",
        )
        for organization_ref in institution.get("operator_refs") or []:
            require(
                f"institution {institution_id}",
                "operator_refs",
                str(organization_ref),
                organizations,
                "organization",
            )

    for item_id, item in inventory.items.items():
        require(
            f"inventory {item_id}",
            "facility_ref",
            str(item.get("facility_ref", "")),
            organizations,
            "organization",
        )
    for offer_id, offer in catalog.offers.items():
        require(
            f"offer {offer_id}",
            "provider_ref",
            str(offer.get("provider_ref", "")),
            organizations,
            "organization",
        )

    workforce_system = world.get_system("workforce")
    workforce = workforce_system.workers
    employments = workforce_system.employments
    for worker_id, worker in workforce.items():
        organization_ref = str(worker.get("organization_ref", ""))
        organization = organizations.get(organization_ref) or {}
        if str(organization.get("kind", "")) == "home_service":
            service_catalog = (organization.get("attributes") or {}).get(
                "service_catalog"
            )
            service_refs = (worker.get("attributes") or {}).get("service_refs")
            if type(service_refs) is not list or not service_refs:
                raise AppPackageError(
                    f"home-service worker {worker_id} requires non-empty "
                    "attributes.service_refs"
                )
            unknown_service_refs = sorted(
                {
                    str(service_ref)
                    for service_ref in service_refs
                    if str(service_ref) not in service_catalog
                }
            )
            if unknown_service_refs:
                raise AppPackageError(
                    f"home-service worker {worker_id} references unknown services "
                    f"{unknown_service_refs} in organization {organization_ref}"
                )
        for place_id in worker.get("service_areas") or []:
            require(
                f"worker {worker_id}",
                "service_areas",
                str(place_id),
                spatial,
                "place",
            )
        employment_ref = str(worker.get("employment_ref", ""))
        require(
            f"worker {worker_id}",
            "employment_ref",
            employment_ref,
            employments,
            "employment",
        )
        if employment_ref:
            employment = employments[employment_ref]
            if str(employment.get("worker_ref", "")) != worker_id or str(
                employment.get("organization_ref", "")
            ) != str(worker.get("organization_ref", "")):
                raise AppPackageError(
                    f"worker {worker_id}.employment_ref is not reciprocal"
                )
    for employment_id, employment in employments.items():
        require(
            f"employment {employment_id}",
            "worker_ref",
            str(employment.get("worker_ref", "")),
            workforce,
            "worker",
        )
        require(
            f"employment {employment_id}",
            "organization_ref",
            str(employment.get("organization_ref", "")),
            organizations,
            "organization",
        )
        require(
            f"employment {employment_id}",
            "place_id",
            str(employment.get("place_id", "")),
            spatial,
            "place",
        )
    for courier_id, courier in world.get_system("dispatch").couriers.items():
        require(
            f"courier {courier_id}",
            "place_id",
            str(courier.get("place_id", "")),
            spatial,
            "place",
        )
    for entity_ref, place_id in world.get_system("spatial").entity_locations.items():
        require(
            f"location {entity_ref}",
            "place_id",
            str(place_id),
            spatial,
            "place",
        )

    identities = world.get_system("identity")
    for credential_id, credential in identities.credentials.items():
        require(
            f"credential {credential_id}",
            "subject_id",
            str(credential.get("subject_id", "")),
            identities.subjects,
            "identity subject",
        )
        issuer_ref = str(credential.get("issuer_ref", ""))
        if (
            issuer_ref
            and issuer_ref not in organizations
            and issuer_ref not in institutions
        ):
            raise AppPackageError(
                f"credential {credential_id}.issuer_ref references unknown issuer {issuer_ref!r}"
            )

    for relationship_id, relationship in world.get_system(
        "relationships"
    ).relationships.items():
        for field in ("subject_ref", "related_ref"):
            require(
                f"relationship {relationship_id}",
                field,
                str(relationship.get(field, "")),
                identities.subjects,
                "identity subject",
            )

    for asset_id, asset in world.get_system("assets").assets.items():
        owner_ref = str(asset.get("owner_ref", ""))
        if (
            owner_ref
            and owner_ref not in identities.subjects
            and owner_ref not in organizations
        ):
            raise AppPackageError(
                f"asset {asset_id}.owner_ref references unknown identity or organization "
                f"{owner_ref!r}"
            )
        require(
            f"asset {asset_id}",
            "place_id",
            str(asset.get("place_id", "")),
            spatial,
            "place",
        )

    networks = world.get_system("networks")
    for edge_id, edge in networks.edges.items():
        require(
            f"network edge {edge_id}",
            "layer_id",
            str(edge.get("layer_id", "")),
            networks.layers,
            "network layer",
        )
        for field in ("origin_ref", "destination_ref"):
            require(
                f"network edge {edge_id}",
                field,
                str(edge.get(field, "")),
                networks.nodes,
                "network node",
            )

    resources = world.get_system("resources")
    for account_ref, account in resources.accounts.items():
        require(
            f"resource account {account_ref}",
            "resource_id",
            str(account.get("resource_id", "")),
            resources.definitions,
            "resource",
        )

    information = world.get_system("information")
    for observation_id, observation in information.observations.items():
        require(
            f"observation {observation_id}",
            "source_ref",
            str(observation.get("source_ref", "")),
            information.sources,
            "information source",
        )
    for policy_id, policy in world.get_system("policy").policies.items():
        source_ref = str(policy.get("source_ref", ""))
        if source_ref.startswith("source:"):
            require(
                f"policy {policy_id}",
                "source_ref",
                source_ref,
                information.sources,
                "information source",
            )

    geography = world.get_system("geography")
    city = geography.city_identity() or {}
    known_areas = {str(city.get("city_id", "")), *spatial}
    actor_registrations = world.actor_runtime.registry.registrations()
    actor_refs = {registration.actor.actor_id for registration in actor_registrations}
    for registration in actor_registrations:
        actor = registration.actor
        for area_ref in actor.projection.area_refs:
            require(
                f"actor {actor.actor_id}",
                "projection.area_refs",
                str(area_ref),
                known_areas,
                "area",
            )
        for organization_ref in actor.projection.organization_refs:
            require(
                f"actor {actor.actor_id}",
                "projection.organization_refs",
                str(organization_ref),
                organizations,
                "organization",
            )
        for institution_ref in actor.projection.institution_refs:
            require(
                f"actor {actor.actor_id}",
                "projection.institution_refs",
                str(institution_ref),
                institutions,
                "institution",
            )

    for app_id, app in world.apps.items():
        binding = getattr(app, "_organization_binding", {}) or {}
        require(
            f"app {app_id}",
            "binding.organization_ref",
            str(binding.get("organization_ref", "")),
            organizations,
            "organization",
        )
        for institution_ref in binding.get("institution_refs") or []:
            require(
                f"app {app_id}",
                "binding.institution_refs",
                str(institution_ref),
                institutions,
                "institution",
            )

    known_parties = {
        *identities.subjects,
        *organizations,
        *institutions,
        *workforce,
        *actor_refs,
    }

    for grant_id, grant in world.get_system("authority").grants.items():
        for field in ("principal_ref", "delegate_ref"):
            require(
                f"authority grant {grant_id}",
                field,
                str(grant.get(field, "")),
                known_parties,
                "world party",
            )

    commitments = world.get_system("commitments").commitments
    for commitment_id, commitment in commitments.items():
        for participant in commitment.get("participants") or []:
            require(
                f"commitment {commitment_id}",
                "participants",
                str(participant),
                known_parties,
                "world party",
            )
        for index, obligation in enumerate(commitment.get("obligations") or []):
            for field in ("obligor_ref", "obligee_ref"):
                require(
                    f"commitment {commitment_id} obligation {index}",
                    field,
                    str(obligation.get(field, "")),
                    known_parties,
                    "world party",
                )

    supply_orders = world.get_system("supply_chain").work_orders
    for work_order_id, work_order in supply_orders.items():
        require(
            f"supply work order {work_order_id}",
            "owner_ref",
            str(work_order.get("owner_ref", "")),
            known_parties,
            "world party",
        )
        require(
            f"supply work order {work_order_id}",
            "organization_ref",
            str(work_order.get("organization_ref", "")),
            organizations,
            "organization",
        )
        require(
            f"supply work order {work_order_id}",
            "destination_place_id",
            str(work_order.get("destination_place_id", "")),
            spatial,
            "place",
        )
        for index, material in enumerate(work_order.get("materials") or []):
            require(
                f"supply work order {work_order_id} material {index}",
                "inventory_ref",
                str(material.get("inventory_ref", "")),
                inventory.items,
                "inventory item",
            )

    review_entities = {
        *known_parties,
        *world.get_system("assets").assets,
        *catalog.products,
        *catalog.offers,
    }
    for review_id, review in world.get_system("reputation").reviews.items():
        require(
            f"review {review_id}",
            "entity_ref",
            str(review.get("entity_ref", "")),
            review_entities,
            "reviewable entity",
        )
        require(
            f"review {review_id}",
            "author_ref",
            str(review.get("author_ref", "")),
            known_parties,
            "world party",
        )

    for message_id, message in world.get_system("communication").messages.items():
        for field in ("sender_ref", "recipient_ref"):
            require(
                f"message {message_id}",
                field,
                str(message.get(field, "")),
                known_parties,
                "world party",
            )

    for observation_id, observation in information.observations.items():
        require(
            f"observation {observation_id}",
            "area",
            str(observation.get("area", "")),
            known_areas,
            "area",
        )
    for policy_id, policy in world.get_system("policy").policies.items():
        require(
            f"policy {policy_id}",
            "jurisdiction",
            str(policy.get("jurisdiction", "")),
            known_areas,
            "jurisdiction",
        )


def has_declared_reference(world, target_kind: str, reference: str) -> bool:
    """Check the existing domain owner directly, without copying its ID table."""
    if target_kind in world.references.resolvers:
        return bool(world.references.resolvers[target_kind](reference))
    owners = {
        "asset": ("assets", "assets"),
        "employment": ("workforce", "employments"),
        "identity": ("identity", "subjects"),
        "information_source": ("information", "sources"),
        "institution": ("institutions", "institutions"),
        "inventory": ("inventory", "items"),
        "network_layer": ("networks", "layers"),
        "network_node": ("networks", "nodes"),
        "offer": ("catalog", "offers"),
        "organization": ("organizations", "organizations"),
        "place": ("spatial", "places"),
        "product": ("catalog", "products"),
        "resource": ("resources", "definitions"),
        "sku": ("catalog", "skus"),
        "worker": ("workforce", "workers"),
    }
    if target_kind == "app":
        return reference in world.apps
    if target_kind == "market":
        area, separator, category = reference.partition("|")
        return bool(separator) and category in world.get_system("market").market.get(
            area, {}
        )
    if target_kind not in owners:
        raise AppPackageError(f"unsupported declared reference target: {target_kind}")
    system, attribute = owners[target_kind]
    return reference in getattr(world.get_system(system), attribute)


def _known_reference_ids(world, target_kind: str) -> set[str]:
    catalog = world.get_system("catalog")
    networks = world.get_system("networks")
    mappings = {
        "asset": world.get_system("assets").assets,
        "employment": world.get_system("workforce").employments,
        "identity": world.get_system("identity").subjects,
        "information_source": world.get_system("information").sources,
        "institution": world.get_system("institutions").institutions,
        "inventory": world.get_system("inventory").items,
        "network_layer": networks.layers,
        "network_node": networks.nodes,
        "offer": catalog.offers,
        "organization": world.get_system("organizations").organizations,
        "place": world.get_system("spatial").places,
        "product": catalog.products,
        "resource": world.get_system("resources").definitions,
        "sku": catalog.skus,
        "worker": world.get_system("workforce").workers,
    }
    if target_kind == "market":
        return {
            f"{area}|{category}"
            for area, categories in world.get_system("market").market.items()
            for category in categories
        }
    if target_kind not in mappings:
        raise AppPackageError(f"unsupported declared reference target: {target_kind}")
    return {str(reference) for reference in mappings[target_kind]}


def _resolve_json_pointer(value: Any, pointer: str, *, owner: str) -> Any:
    current = value
    for encoded in pointer[1:].split("/"):
        token = encoded.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and token in current:
            current = current[token]
            continue
        if isinstance(current, list):
            try:
                current = current[int(token)]
                continue
            except (ValueError, IndexError):
                pass
        raise AppPackageError(f"{owner} declares a missing JSON Pointer {pointer!r}")
    return current


def validate_declared_references(
    world,
    *,
    owner: str,
    value: dict[str, Any],
    declarations: list[dict[str, Any]],
) -> None:
    """Resolve explicitly typed references inside an otherwise private JSON tree."""

    for declaration in declarations:
        pointer = str(declaration["path"])
        target_kind = str(declaration["target_kind"])
        cardinality = str(declaration["cardinality"])
        resolved = _resolve_json_pointer(value, pointer, owner=owner)
        if cardinality == "one":
            references = [resolved] if isinstance(resolved, str) else None
        else:
            references = resolved if isinstance(resolved, list) else None
        if references is None or any(
            not isinstance(reference, str) or not reference.strip()
            for reference in references
        ):
            raise AppPackageError(
                f"{owner} reference {pointer!r} does not match cardinality "
                f"{cardinality!r}"
            )
        if len(set(references)) != len(references):
            raise AppPackageError(f"{owner} reference {pointer!r} contains duplicates")
        known = _known_reference_ids(world, target_kind)
        for reference in references:
            if reference not in known:
                raise AppPackageError(
                    f"{owner} reference {pointer!r} targets unknown "
                    f"{target_kind} {reference!r}"
                )


def install_world_data_models(world, plan: dict[str, Any]) -> None:
    """Install mechanism parameters before spatial indexes or records are built."""

    world_data = world.get_system("world_data")
    for pack_entry in plan["base_packs"]:
        pack = resolve_world_data_pack(pack_entry["ref"])
        if pack.content_digest != pack_entry["content_digest"]:
            raise AppPackageError(f"World Data Pack digest mismatch: {pack.reference}")
        _operations, pack_dynamics = pack.load_operations(pack_entry.get("selectors"))
        if pack_dynamics:
            world_data.install_models(
                pack_dynamics.get("profiles", {}).get("mechanisms", {})
            )


def materialize_world_data_plan(
    world,
    plan: dict[str, Any],
    *,
    task_id: str,
) -> tuple[list[tuple[str, str, dict[str, Any]]], list[dict[str, Any]]]:
    layers: list[dict[str, Any]] = []
    dynamics: list[tuple[str, str, dict[str, Any]]] = []
    install_world_data_models(world, plan)
    for pack_entry in plan["base_packs"]:
        pack = resolve_world_data_pack(pack_entry["ref"])
        if pack.content_digest != pack_entry["content_digest"]:
            raise AppPackageError(f"World Data Pack digest mismatch: {pack.reference}")
        layer_id = f"pack:{pack.manifest['pack_id']}@{pack.manifest['version']}"
        operations, pack_dynamics = pack.load_operations(pack_entry.get("selectors"))
        summary = _apply_layer(
            world,
            layer_id=layer_id,
            layer_kind="base_pack",
            operations=operations,
        )
        layers.append(
            {
                **summary,
                "ref": pack.reference,
            }
        )
        if pack_dynamics:
            dynamics.append((layer_id, "base_pack", pack_dynamics))

    for overlay in plan.get("organization_overlays") or []:
        operations = overlay.get("operations") or []
        if operations:
            layers.append(
                _apply_layer(
                    world,
                    layer_id=str(overlay["overlay_id"]),
                    layer_kind="organization_package",
                    operations=operations,
                )
            )
        if overlay.get("dynamics"):
            dynamics.append(
                (
                    str(overlay["overlay_id"]),
                    "organization_package",
                    overlay["dynamics"],
                )
            )

    persona_overlay = plan.get("persona_overlay") or {}
    persona_operations = persona_overlay.get("operations") or []
    if persona_operations:
        layers.append(
            _apply_layer(
                world,
                layer_id=str(persona_overlay["overlay_id"]),
                layer_kind="persona_overlay",
                operations=persona_operations,
            )
        )
    if persona_overlay.get("dynamics"):
        dynamics.append(
            (
                str(persona_overlay["overlay_id"]),
                "persona_overlay",
                persona_overlay["dynamics"],
            )
        )

    task_overlay = plan.get("task_overlay") or {}
    if task_overlay.get("operations"):
        raise AppPackageError("resolved Task overlay operations must be empty")

    # A task place only becomes part of the routable city when it explicitly
    # opts in through attributes.geography. The compiler owns generated node
    # and link IDs, then the final artifact digest is frozen into the manifest.
    if world.ctx.has_system("geography"):
        geography = world.get_system("geography")
        if geography.installed:
            added_places = geography.compile_place_anchors(
                world.get_system("spatial").places
            )
            if added_places and world.ctx.has_system("traffic"):
                world.get_system("traffic").initialize()

    _validate_references(world)
    world.get_system("organizations").validate_channels()
    return dynamics, layers


def finalize_world_build(
    world,
    *,
    task_id: str,
    plan_digest: str,
    data_layers: list[dict[str, Any]],
    dynamics_layers: list[dict[str, Any]],
    dynamics_declaration: dict[str, Any],
) -> dict[str, Any]:
    value = {
        "schema_id": WORLD_DATA_BUILD_MANIFEST_SCHEMA_ID,
        "engine_version": ENGINE_VERSION,
        "task_id": task_id,
        "world_seed": world.rng.seed,
        "world_epoch": world.clock.epoch.isoformat(),
        "plan_digest": plan_digest,
        "layers": deepcopy(data_layers),
        "dynamics_layers": deepcopy(dynamics_layers),
        "dynamics_digest": content_digest(dynamics_declaration),
    }
    value["artifacts"] = [
        artifact
        for artifact in (
            (
                world.get_system("geography").artifact_lock()
                if world.ctx.has_system("geography")
                else None
            ),
        )
        if artifact is not None
    ]
    value["build_digest"] = content_digest(value)
    world.get_system("world_data").finalize(value)
    return value
