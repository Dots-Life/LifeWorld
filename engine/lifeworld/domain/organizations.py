"""Organizations, merchants, service locations, and operating hours."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from .interruptions import OperationalInterruptionMixin
from ..core.business_time import validate_opening_hours
from .business_hours import opening_schedule
from ..core.business_truth import (
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected


class OrganizationSystem(OperationalInterruptionMixin, BaseSystem):
    name = "organizations"
    business_records = (
        BusinessRecordContract(
            "organizations.organization",
            "organization_id",
            (
                scalar_field("active", "scalar.boolean"),
                scalar_field("kind", "scalar.text"),
                scalar_field("organization_id", "scalar.identifier"),
                scalar_field("place_id", "scalar.identifier", optional=True),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "organization.search",
                    "results[]",
                    ("active", "kind", "organization_id", "place_id"),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.organizations: dict[str, dict[str, Any]] = {}
        self.storefronts = {}
        self.supply_links = {}
        self.role_contacts = {}

    def _resource_aliases(self, reference):
        row = self.organizations.get(reference) or self.organizations.get(
            reference.removeprefix("organization:")
        )
        return ("organization-kind:" + row["kind"],) if row else ()

    def register(self) -> None:
        self.ctx.kernel.registry.register_resource_resolver(
            "organization:", self._resource_aliases
        )
        self.register_interruptions()
        self.ctx.bus.subscribe(
            "OrganizationRegistered",
            self._on_registered,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("organization.register", self._plan_register)
        registry.register_query("organization.read", self._query_read)
        registry.register_query("organization.search", self._query_search)
        registry.register_query("organization.private.read", self._query_private)
        registry.register_query("organization.storefront.read", self._query_storefront)
        registry.register_query(
            "organization.storefront.search", self._query_storefronts
        )

    def add(
        self,
        organization_id: str,
        name: str,
        kind: str,
        *,
        place_id: str = "",
        opening_hours: dict[str, list[list[int]]] | None = None,
        attributes: dict[str, Any] | None = None,
        parent_ref: str = "",
        operator_ref: str = "",
        brand_ref: str = "",
        capacity_bindings: dict[str, str] | None = None,
    ) -> None:
        if any(type(ref) is not str for ref in (parent_ref, operator_ref, brand_ref)):
            raise ValueError("organization relationships must be explicit references")
        self.organizations[organization_id] = {
            "organization_id": organization_id,
            "parent_ref": parent_ref,
            "operator_ref": operator_ref or organization_id,
            "brand_ref": brand_ref,
            "capacity_bindings": deepcopy(capacity_bindings or {}),
            "name": name,
            "kind": kind,
            "place_id": place_id,
            "opening_hours": validate_opening_hours(
                {"default": [[0, 24]]} if opening_hours is None else opening_hours
            ),
            "attributes": deepcopy(attributes or {}),
            "active": True,
        }
        if place_id and self.ctx.has_system("spatial"):
            spatial = self.ctx.get_system("spatial")
            if place_id in spatial.places:
                spatial.entity_locations[organization_id] = place_id
        # Organization and Institution are distinct domain entities. Their
        # operating relation is declared explicitly on Institution.operator_refs.

    def get(self, organization_id: str) -> dict[str, Any] | None:
        value = self.organizations.get(organization_id)
        return deepcopy(value) if value else None

    def is_open(self, organization_id: str, at_sec: int | None = None) -> bool:
        organization = self.organizations.get(organization_id)
        if not organization or not organization["active"]:
            return False
        moment = self.ctx.clock.at(
            self.ctx.clock.seconds() if at_sec is None else at_sec
        )
        sec = self.ctx.clock.sec_of(moment)
        return self.operational_available(
            organization_id, sec, sec + 1
        ) and opening_schedule(self.ctx, organization["opening_hours"]).is_open(moment)

    def _tenant_allows_data(
        self, organization: dict[str, Any], constraints: dict[str, Any]
    ) -> bool:
        mode = str(constraints.get("_tenant_mode", "")).strip()
        operator_ref = str(constraints.get("_tenant_operator_ref", "")).strip()
        organization_id = str(organization.get("organization_id", ""))
        if mode == "provider_portal":
            return bool(operator_ref) and organization_id == operator_ref
        scope = constraints.get("_tenant_provider_scope") or {}
        refs = {str(item) for item in scope.get("organization_refs", [])}
        kinds = {str(item) for item in scope.get("organization_kinds", [])}
        institutions = {str(item) for item in scope.get("institution_refs", [])}
        if not refs and not kinds and not institutions:
            return True
        if organization_id in refs or organization.get("kind") in kinds:
            return True
        return (
            str((organization.get("attributes") or {}).get("institution_ref", ""))
            in institutions
        )

    def _tenant_allows(self, organization_id: str, constraints: dict[str, Any]) -> bool:
        organization = self.organizations.get(organization_id)
        return bool(
            organization and self._tenant_allows_data(organization, constraints)
        )

    def _plan_register(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        organization_id = str(payload.get("organization_id", "")).strip()
        name = str(payload.get("name", "")).strip()
        kind = str(payload.get("kind", "")).strip()
        if not organization_id or not name or not kind:
            raise CommandRejected(
                "invalid_organization",
                "organization_id, name, and kind are required",
            )
        candidate = {
            "organization_id": organization_id,
            "kind": kind,
            "attributes": dict(payload.get("attributes") or {}),
        }
        auth_scoped = bool(
            str(command.authorization.get("_tenant_mode", "")).strip()
            or command.authorization.get("_tenant_operator_ref")
            or command.authorization.get("_tenant_provider_scope")
        )
        if auth_scoped and not self._tenant_allows_data(
            candidate, command.authorization
        ):
            raise CommandRejected(
                "organization_tenant_violation",
                "organization is outside the app tenant",
            )
        try:
            hours = validate_opening_hours(
                payload.get("opening_hours", {"default": [[0, 24]]})
            )
            opening_schedule(self.ctx, hours)
        except ValueError as exc:
            raise CommandRejected("invalid_opening_hours", str(exc)) from exc
        return CommandPlan(
            result={"organization_id": organization_id},
            events=(
                Event(
                    "OrganizationRegistered",
                    {
                        "organization_id": organization_id,
                        "parent_ref": str(payload.get("parent_ref", "")),
                        "capacity_bindings": deepcopy(
                            payload.get("capacity_bindings", {})
                        ),
                        "name": name,
                        "kind": kind,
                        "place_id": str(payload.get("place_id", "")),
                        "opening_hours": hours,
                        "attributes": dict(payload.get("attributes") or {}),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"organization:{organization_id}",),
        )

    def _on_registered(self, event: Event) -> None:
        self.add(**event.payload)

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        organization_id = str(payload.get("organization_id", ""))
        if not self._tenant_allows(organization_id, constraints):
            return {"organization": None}
        organization = self.get(organization_id)
        authorized_kind = str(constraints.get("kind", ""))
        if organization and authorized_kind and organization["kind"] != authorized_kind:
            organization = None
        if organization:
            organization["open_now"] = self.is_open(organization_id)
        return {"organization": organization}

    def _query_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        kind = str(constraints.get("kind", "") or payload.get("kind", ""))
        place_id = str(payload.get("place_id", ""))
        results = []
        for organization_id, organization in self.organizations.items():
            if not self._tenant_allows(organization_id, constraints):
                continue
            if kind and organization["kind"] != kind:
                continue
            if place_id and organization["place_id"] != place_id:
                continue
            row = deepcopy(organization)
            row["open_now"] = self.is_open(organization_id)
            results.append(row)
        return {"results": results}

    def _private_dataset(self):
        if not self.ctx.has_system("datasets"):
            raise CommandRejected(
                "datasets_unavailable",
                "Organization private data requires an installed dataset plan",
            )
        return self.ctx.get_system("datasets")

    def _private_value(
        self, organization_id, collection, *, key="", limit=100, cursor=None
    ):
        from worldengine_sdk import PluginError

        dataset = self._private_dataset()
        owner = "organization:" + organization_id
        try:
            view = dataset.bound_view(owner, collection)
            projection = view.get("projection")
            if projection is not None:
                row = dataset.get(owner, collection, projection["key"])
                if row is None or projection["field"] not in row.data:
                    raise PluginError(
                        "dataset_projection_missing",
                        f"{owner}/{collection}: configuration row or field is absent",
                    )
                value = deepcopy(row.data[projection["field"]])
                return value.get(key) if key and isinstance(value, dict) else value
            if key:
                row = dataset.get(owner, collection, key)
                return None if row is None else row.data
            page = dataset.list(owner, collection, limit=limit, cursor=cursor)
            return {
                "items": [
                    dict(key=row.key, data=row.data, revision=row.revision)
                    for row in page.items
                ],
                "next_cursor": page.next_cursor,
            }
        except PluginError as exc:
            raise CommandRejected(exc.code, str(exc)) from exc

    def private_view(
        self,
        organization_refs: tuple[str, ...] | list[str],
        collection_names: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any]:
        # Actor context is bounded; large collections supply a first page, while
        # explicitly declared small configuration projections preserve their
        # actual business value. No table is copied into OrganizationSystem.
        return {
            organization_id: {
                name: self._private_value(organization_id, name)
                for name in collection_names
            }
            for organization_id in organization_refs
        }

    def _query_private(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        tenant = str(constraints.get("_tenant_operator_ref", "")).strip()
        requested = str(payload.get("organization_id", "")).strip()
        if not tenant or (requested and requested != tenant):
            raise CommandRejected(
                "organization_tenant_violation",
                "organization private data is outside the app tenant",
            )
        collection = str(payload.get("collection", "")).strip()
        allowed = {str(item) for item in constraints.get("private_collections", [])}
        if not allowed or (collection and collection not in allowed):
            raise CommandRejected(
                "organization_private_collection_denied",
                "organization private data requires explicit collection grants",
            )
        if not collection:
            visible = sorted(
                set(self._private_dataset().aliases("organization:" + tenant)) & allowed
            )
            return {"organization_id": tenant, "collections": visible}
        key = str(payload.get("key", "")).strip()
        value = self._private_value(
            tenant,
            collection,
            key=key,
            limit=payload.get("limit", 100),
            cursor=payload.get("cursor"),
        )
        return {
            "organization_id": tenant,
            "collection": collection,
            "key": key,
            "value": value,
        }

    def install_storefront(self, row):
        from .organization_channels import install_storefront

        install_storefront(self, row)

    def install_supply_link(self, row):
        from .organization_channels import install_supply_link

        install_supply_link(self, row)

    def bind_role_contact(self, organization_ref, role_id, actor_ref, display_name):
        if organization_ref not in self.organizations:
            raise ValueError("Actor contact must reference an existing organization")
        self.role_contacts[actor_ref] = {
            "organization_ref": organization_ref,
            "role_id": role_id,
            "actor_ref": actor_ref,
            "display_name": display_name,
        }

    def validate_channels(self, *, check_installations=False):
        from .organization_channels import validate_references

        validate_references(self, check_installations=check_installations)

    def _query_storefront(self, payload, actor_ref, resource_ref, constraints):
        from .organization_channels import query_read

        return query_read(self, payload, actor_ref, constraints)

    def _query_storefronts(self, payload, actor_ref, resource_ref, constraints):
        from .organization_channels import query_search

        return query_search(self, payload, actor_ref, constraints)

    def snapshot(self) -> dict[str, Any]:
        return {
            "interruptions": deepcopy(self.interruptions),
            "organizations": deepcopy(self.organizations),
            "storefronts": deepcopy(self.storefronts),
            "supply_links": deepcopy(self.supply_links),
            "role_contacts": deepcopy(self.role_contacts),
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.interruptions = deepcopy(state["interruptions"])
        self.storefronts = deepcopy(state["storefronts"])
        self.supply_links = deepcopy(state["supply_links"])
        self.role_contacts = deepcopy(state["role_contacts"])
        self.organizations = deepcopy(state.get("organizations", {}))
