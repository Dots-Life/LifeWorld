from datetime import datetime
from types import SimpleNamespace

import pytest

from lifeworld.domain.institutions import InstitutionSystem
from lifeworld.domain.organizations import OrganizationSystem
from lifeworld.domain.reservations import ReservationSystem
from lifeworld.domain.workforce import WorkforceSystem
from lifeworld.kernel import CommandRejected


def auth(
    mode="multi_provider_marketplace",
    *,
    operator="",
    institutions=(),
    refs=(),
    kinds=(),
    scoped_institutions=(),
):
    return {
        "_tenant_mode": mode,
        "_tenant_operator_ref": operator,
        "_tenant_institution_refs": list(institutions),
        "_tenant_provider_scope": {
            "organization_refs": list(refs),
            "organization_kinds": list(kinds),
            "institution_refs": list(scoped_institutions),
        },
    }


class _Clock:
    epoch = datetime(2026, 1, 1)

    def now(self):
        return self.epoch


def test_organization_private_uses_only_operator_ref_and_marketplace_scope():
    system = object.__new__(OrganizationSystem)
    system.organizations = {
        "operator-a": {
            "organization_id": "operator-a",
            "kind": "provider",
            "active": True,
            "attributes": {},
        },
        "operator-b": {
            "organization_id": "operator-b",
            "kind": "provider",
            "active": True,
            "attributes": {},
        },
    }
    system.ctx = SimpleNamespace(clock=_Clock())

    assert system._tenant_allows(
        "operator-a", auth("provider_portal", operator="operator-a")
    )
    assert not system._tenant_allows(
        "operator-b", auth("provider_portal", operator="operator-a")
    )
    assert system._tenant_allows("operator-b", auth(refs=("operator-b",)))
    assert not system._tenant_allows("operator-a", auth(refs=("operator-b",)))

    with pytest.raises(CommandRejected):
        system._query_private(
            {"organization_id": "operator-a", "collection": "secret"},
            "user",
            "",
            {
                "_tenant_organization_ref": "operator-a",
                "private_collections": ["secret"],
            },
        )


def _home_service_org(organization_id):
    """A home-service provider with the public service catalog the App requires."""
    return {
        "organization_id": organization_id,
        "kind": "home_service",
        "name": "provider",
        "attributes": {
            "service_catalog": {
                "service:home-care": {
                    "display_name": "照护",
                    "group": "care",
                    "pricing": {
                        "hourly_rate": 80,
                        "minimum_hours": 1,
                        "maximum_hours": 8,
                        "currency": "CNY",
                        "cancellation_policy": "free_before_start",
                    },
                    "skill": "照护",
                },
            }
        },
    }


def _care_worker(worker_id, organization_ref):
    return {
        "worker_id": worker_id,
        "place_id": "",
        "organization_ref": organization_ref,
        "skills": ["照护"],
        "active": True,
        "attributes": {"service_refs": ["service:home-care"]},
    }


def test_workforce_scope_allows_multiple_providers_and_filters_outside_scope():
    organizations = object.__new__(OrganizationSystem)
    organizations.organizations = {
        "provider-a": _home_service_org("provider-a"),
        "provider-b": _home_service_org("provider-b"),
        "provider-c": {
            "organization_id": "provider-c",
            "kind": "other",
            "name": "other",
        },
    }
    workforce = object.__new__(WorkforceSystem)
    workforce.ctx = SimpleNamespace(
        get_system=lambda name: organizations, has_system=lambda name: name == "organizations"
    )
    workforce.workers = {
        "worker-a": _care_worker("worker-a", "provider-a"),
        "worker-b": _care_worker("worker-b", "provider-b"),
        "worker-c": {
            "worker_id": "worker-c",
            "place_id": "",
            "organization_ref": "provider-c",
            "skills": ["照护"],
            "active": True,
            "attributes": {},
        },
    }

    constraints = auth(refs=("provider-a", "provider-b"))
    rows = workforce._query_search({}, "user", "", constraints)["workers"]
    assert {row["worker_id"] for row in rows} == {"worker-a", "worker-b"}
    assert workforce._provider_allowed("provider-a", {}, constraints)
    assert not workforce._provider_allowed("provider-c", {}, constraints)
    assert workforce._provider_allowed("provider-c", {}, auth(kinds=("other",)))


def test_reservation_scope_covers_provider_and_institution_refs():
    reservations = object.__new__(ReservationSystem)
    reservations.ctx = SimpleNamespace(
        has_system=lambda name: False,
        get_system=lambda name: None,
    )
    own = {"owner_ref": "provider-a", "attributes": {}}
    second = {"owner_ref": "provider-b", "attributes": {}}
    outside = {"owner_ref": "provider-c", "attributes": {}}
    institution = {
        "owner_ref": "provider-c",
        "attributes": {"institution_ref": "inst-c"},
    }
    constraints = auth(
        refs=("provider-a", "provider-b"), scoped_institutions=("inst-c",)
    )
    assert reservations._tenant_resource_allowed(own, constraints)
    assert reservations._tenant_resource_allowed(second, constraints)
    assert reservations._tenant_resource_allowed(institution, constraints)
    assert not reservations._tenant_resource_allowed(outside, constraints)
    assert reservations._tenant_resource_allowed(
        {"owner_ref": "operator-a", "attributes": {}},
        auth("provider_portal", operator="operator-a"),
    )
    assert not reservations._tenant_resource_allowed(
        {"owner_ref": "operator-b", "attributes": {}},
        auth("provider_portal", operator="operator-a"),
    )


def test_institution_scope_and_provider_portal_ownership_are_separate():
    institutions = object.__new__(InstitutionSystem)
    institutions.institutions = {
        "inst-a": {
            "institution_id": "inst-a",
            "kind": "clinic",
            "operator_refs": ["operator-a"],
        },
        "inst-b": {
            "institution_id": "inst-b",
            "kind": "clinic",
            "operator_refs": ["operator-b"],
        },
        "inst-c": {
            "institution_id": "inst-c",
            "kind": "pharmacy",
            "operator_refs": ["operator-c"],
        },
    }
    marketplace = auth(
        refs=("operator-a", "operator-b"), scoped_institutions=("inst-c",)
    )
    assert institutions._tenant_allows("inst-a", marketplace)
    assert institutions._tenant_allows("inst-b", marketplace)
    assert institutions._tenant_allows("inst-c", marketplace)
    assert not institutions._tenant_allows("inst-a", auth(refs=("operator-b",)))
    portal = auth("provider_portal", operator="operator-a", institutions=("inst-a",))
    assert institutions._tenant_allows("inst-a", portal)
    assert not institutions._tenant_allows("inst-b", portal)
