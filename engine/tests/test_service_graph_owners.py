"""App service edges respect personal, private-App and institution ownership."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from lifeworld.apps.kernel_protocol import AppPermissionProfile, KernelCapabilityGrant
from lifeworld.plugins.service_contracts import validate_service_graph


SCHEMA = dict(type="object", properties={}, required=[], additionalProperties=False)
CONTRACT = dict(kind="query", input_schema=SCHEMA, output_schema=SCHEMA)


def graph(kind, owner):
    app = SimpleNamespace(
        package=SimpleNamespace(
            app_id="notes",
            service_requirements={"home": dict(operation="notes.home", **CONTRACT)},
        ),
        binding=dict(
            service_bindings={"home": "ledger"},
            instance_refs=["ledger"],
            operator_ref=owner if kind == "organization" else "",
        ),
        permissions=AppPermissionProfile(
            "notes", (KernelCapabilityGrant("notes.home", ("plugin:ledger",)),)
        ),
    )
    owner_field = dict(person="actor_id", app="app_id", organization="operator_ref")[
        kind
    ]
    provider = dict(
        instance_id="ledger",
        component_owner=dict(kind=kind, ref=owner),
        owner_app_id=owner if kind == "app" else "",
        binding={
            owner_field: owner,
            "app_interfaces": {"notes": {"query": ["notes.home"]}},
        },
        scope_owners=[owner] if kind == "organization" else [],
        service_exports={"notes.home": CONTRACT},
    )
    return app, provider


@pytest.mark.parametrize(
    "kind,owner",
    [("person", "alice"), ("app", "notes"), ("organization", "org:office")],
)
def test_owned_services_use_the_same_contract_and_explicit_grants(kind, owner):
    app, provider = graph(kind, owner)
    assert validate_service_graph([app], [provider], actor_id="alice") == ("ledger",)
    changed = deepcopy(provider)
    changed["binding"]["app_interfaces"] = {}
    with pytest.raises(ValueError, match="has not authorized"):
        validate_service_graph([app], [changed], actor_id="alice")
    changed = deepcopy(app)
    changed.permissions = AppPermissionProfile("notes", ())
    with pytest.raises(ValueError, match="App has no grant"):
        validate_service_graph([changed], [provider], actor_id="alice")


def test_declaring_a_personal_provider_does_not_grant_another_persons_records():
    app, provider = graph("person", "bob")
    with pytest.raises(ValueError, match="belongs to another person"):
        validate_service_graph([app], [provider], actor_id="alice")
    provider["binding"]["actor_id"] = "alice"
    with pytest.raises(ValueError, match="binding disagrees"):
        validate_service_graph([app], [provider], actor_id="alice")


def test_private_app_components_cannot_be_laundered_through_another_app():
    app, provider = graph("app", "another-client")
    with pytest.raises(ValueError, match="belongs to another App"):
        validate_service_graph([app], [provider], actor_id="alice")
    provider["owner_app_id"] = "notes"
    with pytest.raises(ValueError, match="belongs to another App"):
        validate_service_graph([app], [provider], actor_id="alice")
