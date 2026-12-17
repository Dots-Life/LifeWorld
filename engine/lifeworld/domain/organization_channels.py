"""Typed organization storefronts, shared stock links and Task-bound contacts.

Definitions belong to OrganizationSystem. Catalog owns offers, Inventory owns
quantities, and Task Actor bindings own the people reachable through each role.
"""

from __future__ import annotations

from copy import deepcopy

from ..authoring.schema import array_schema as arr
from ..authoring.schema import object_schema as obj
from ..authoring.schema import validate_value
from ..kernel import CommandRejected

TEXT = {"type": "string"}
REF = {"type": "string", "minLength": 1}
STOREFRONT_SCHEMA = obj(
    {
        "storefront_id": REF,
        "organization_ref": REF,
        "app_id": REF,
        "channel": REF,
        "name": REF,
        "place_ref": TEXT,
        "offer_refs": arr(REF),
        "service_resource_refs": arr(REF),
        "contact_role_ids": arr(REF),
    },
    [
        "storefront_id",
        "organization_ref",
        "app_id",
        "channel",
        "name",
        "place_ref",
        "offer_refs",
        "service_resource_refs",
        "contact_role_ids",
    ],
)
SUPPLY_LINK_SCHEMA = obj(
    {
        "link_id": REF,
        "organization_ref": REF,
        "sku_ref": REF,
        "inventory_ref": REF,
        "facility_ref": REF,
        "relationship": {"type": "string", "enum": ["owned", "contracted"]},
    },
    [
        "link_id",
        "organization_ref",
        "sku_ref",
        "inventory_ref",
        "facility_ref",
        "relationship",
    ],
)


def install_storefront(system, row):
    validate_value(row, STOREFRONT_SCHEMA, path="storefronts")
    for key in ("offer_refs", "service_resource_refs", "contact_role_ids"):
        if len(row[key]) != len(set(row[key])):
            raise ValueError(f"storefront {key} must be unique")
    system.storefronts[row["storefront_id"]] = deepcopy(row)


def install_supply_link(system, row):
    validate_value(row, SUPPLY_LINK_SCHEMA, path="supply_links")
    system.supply_links[row["link_id"]] = deepcopy(row)


def validate_references(system, *, check_installations=False):
    ctx = system.ctx
    spatial = ctx.get_system("spatial")
    catalog = ctx.get_system("catalog")
    inventory = ctx.get_system("inventory")
    resources = ctx.get_system("resources")
    for organization in system.organizations.values():
        bindings = organization.get("capacity_bindings", {})
        if type(bindings) is not dict or set(bindings) - {"dispatch"}:
            raise ValueError(
                "organization.capacity_bindings supports the published dispatch role"
            )
        for purpose, ref in bindings.items():
            resource = (
                ctx.get_system("capacity").resources.get(ref)
                if type(ref) is str
                else None
            )
            if not resource or resource["owner_ref"] != organization["organization_id"]:
                raise ValueError(
                    f"organization {organization['organization_id']} capacity binding {purpose} must reference its own capacity"
                )
        cursor, visited = organization["organization_id"], set()
        while cursor:
            if cursor in visited or cursor not in system.organizations:
                raise ValueError(
                    "organization parent_ref must be an existing, acyclic organization reference"
                )
            visited.add(cursor)
            cursor = system.organizations[cursor].get("parent_ref", "")
    seen = set()
    for row in system.supply_links.values():
        if (
            row["organization_ref"] not in system.organizations
            or row["facility_ref"] not in system.organizations
        ):
            raise ValueError(
                f"supply link {row['link_id']} references an unknown organization/facility"
            )
        facility = system.organizations[row["facility_ref"]]
        if (
            row["relationship"] == "owned"
            and row["facility_ref"] != row["organization_ref"]
            and facility.get("parent_ref") != row["organization_ref"]
        ):
            raise ValueError(
                "owned supply facility must belong to the organization; use contracted for an independent supplier"
            )
        item = inventory.items.get(row["inventory_ref"])
        if (
            row["sku_ref"] not in catalog.skus
            or not item
            or item["sku_ref"] != row["sku_ref"]
            or item["facility_ref"] != row["facility_ref"]
        ):
            raise ValueError(
                f"supply link {row['link_id']} must match the Inventory-owned SKU and facility"
            )
        pair = (row["organization_ref"], row["inventory_ref"])
        if pair in seen:
            raise ValueError(
                "one organization cannot count the same stock through duplicate supply links"
            )
        seen.add(pair)
    for row in system.storefronts.values():
        org = row["organization_ref"]
        if org not in system.organizations or (
            row["place_ref"] and row["place_ref"] not in spatial.places
        ):
            raise ValueError(
                f"storefront {row['storefront_id']} references an unknown organization/place"
            )
        for ref in row["offer_refs"]:
            offer = catalog.offers.get(ref)
            if (
                not offer
                or offer["provider_ref"] != org
                or offer["channel"] != row["channel"]
            ):
                raise ValueError(
                    f"storefront {row['storefront_id']} offer ownership/channel mismatch: {ref}"
                )
            if offer["sku_ref"] and not any(
                link["organization_ref"] == org and link["sku_ref"] == offer["sku_ref"]
                for link in system.supply_links.values()
            ):
                raise ValueError(
                    f"storefront {row['storefront_id']} SKU has no declared stock source: {ref}"
                )
        for ref in row["service_resource_refs"]:
            resource = resources.definitions.get(ref)
            if not resource or resource["owner_ref"] != org:
                raise ValueError(
                    f"storefront {row['storefront_id']} service resource must belong to the organization: {ref}"
                )
        if check_installations:
            try:
                ctx.get_app(row["app_id"])
            except KeyError as exc:
                raise ValueError(
                    f"storefront {row['storefront_id']} App is not installed"
                ) from exc
            for role in row["contact_role_ids"]:
                if not any(
                    contact["organization_ref"] == org and contact["role_id"] == role
                    for contact in system.role_contacts.values()
                ):
                    raise ValueError(
                        f"storefront {row['storefront_id']} advertised role has no Task-bound Actor: {role}"
                    )


def present_storefront(system, row, actor_ref, query=""):
    ctx = system.ctx
    inventory = ctx.get_system("inventory")
    offers = []
    for ref in row["offer_refs"]:
        offer = ctx.kernel.query_truth(
            "catalog.offer.read", {"offer_id": ref}, actor_ref
        )["offer"]
        if not offer:
            raise RuntimeError("storefront lost a compiled offer reference")
        if query and query.casefold() not in offer["name"].casefold():
            continue
        stock_ids = {
            link["inventory_ref"]
            for link in system.supply_links.values()
            if link["organization_ref"] == row["organization_ref"]
            and link["sku_ref"] == offer["sku_ref"]
        }
        quantity = sum(inventory.get_available(identity) for identity in stock_ids)
        offers.append(
            {
                "offer_id": ref,
                "name": offer["name"],
                "sku_ref": offer["sku_ref"],
                "price": offer["price"],
                "currency": offer["currency"],
                "available_quantity": quantity,
                "available": offer["active"]
                and (quantity > 0 if offer["sku_ref"] else True),
            }
        )
    contacts = [
        {
            "role_id": c["role_id"],
            "actor_ref": c["actor_ref"],
            "display_name": c["display_name"],
        }
        for c in system.role_contacts.values()
        if c["organization_ref"] == row["organization_ref"]
        and c["role_id"] in row["contact_role_ids"]
    ]
    return {
        "storefront_id": row["storefront_id"],
        "organization_ref": row["organization_ref"],
        "app_id": row["app_id"],
        "channel": row["channel"],
        "name": row["name"],
        "place_ref": row["place_ref"],
        "is_open": system.is_open(row["organization_ref"]),
        "offers": offers,
        "service_resource_refs": list(row["service_resource_refs"]),
        "contacts": contacts,
    }


def query_read(system, payload, actor_ref, constraints):
    row = system.storefronts.get(str(payload.get("storefront_id", "")))
    if row and not system._tenant_allows_data(
        system.organizations[row["organization_ref"]], constraints
    ):
        raise CommandRejected(
            "storefront_outside_scope", "storefront is outside App scope"
        )
    return {"storefront": present_storefront(system, row, actor_ref) if row else None}


def query_search(system, payload, actor_ref, constraints):
    return {
        "storefronts": [
            present_storefront(system, row, actor_ref, str(payload.get("query", "")))
            for row in system.storefronts.values()
            if (not payload.get("app_id") or row["app_id"] == payload["app_id"])
            and (
                not payload.get("organization_ref")
                or row["organization_ref"] == payload["organization_ref"]
            )
            and system._tenant_allows_data(
                system.organizations[row["organization_ref"]], constraints
            )
        ]
    }
