from __future__ import annotations

import json
from pathlib import Path

import pytest

import lifeworld.task_package.runtime_capabilities as runtime_capability_contract
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.compiler import _validate_agent_runtime
from lifeworld.task_package.runtime_capabilities import (
    RUNTIME_CAPABILITY_CATALOG_PATH,
    RUNTIME_CAPABILITY_CATALOG_SCHEMA_ID,
    RUNTIME_PROVIDER_ROLES,
    RuntimeCapabilityContractError,
    load_runtime_capability_catalog,
)

ROOT = Path(__file__).resolve().parents[1]
TASK_ROOT = ROOT / "packages/task"
CATALOG_CAPABILITIES = (
    "computer.cua",
    "computer.shell",
    "time.ordinary_sleep",
    "user.ask.sync",
    "user.input.native",
    "trajectory.sync",
    "model.service.shared",
    "agent.final_message.explicit",
    "app.gui",
    "app.mcp",
    "app.client.web_desktop",
    "app.client.native",
)
# A Task states only what it intrinsically needs. Anything that follows from the
# product surface -- the desktop, the shell, ordinary sleep, the App surface
# itself -- comes from the World-owned interface profile, so a Task naming it
# could only ever agree redundantly or contradict the interface being run.
IMMEDIATE_CAPABILITIES = (
    "user.ask.sync",
    "model.service.shared",
    "agent.final_message.explicit",
)
LONG_HORIZON_CAPABILITIES = IMMEDIATE_CAPABILITIES
# Authored incoming conversations use the harness's native Ask tool. The main
# session's final text is a delivery, not an implicit question to the Actor.
INTERFACE_OWNED = ("computer.cua", "computer.shell", "time.ordinary_sleep", "app.gui")

EXPECTED_ROLE_BINDINGS = {
    "app.gui": ("agent", "environment"),
    "app.mcp": ("agent", "environment"),
    "app.client.web_desktop": ("environment",),
    "app.client.native": ("environment",),
    "computer.cua": ("agent", "environment"),
    "computer.shell": ("agent", "environment"),
    "time.ordinary_sleep": ("agent", "environment"),
    "user.ask.sync": ("agent", "environment"),
    "user.input.native": ("agent", "environment"),
    "trajectory.sync": ("agent", "controller", "environment"),
    "model.service.shared": ("agent", "controller", "environment"),
    "agent.final_message.explicit": ("agent", "controller", "environment"),
}


class _DictSubclass(dict):
    pass


class _ListSubclass(list):
    pass


class _StringSubclass(str):
    pass


def _maintained_task_manifests() -> dict[str, Path]:
    manifests: dict[str, Path] = {}
    for path in sorted(TASK_ROOT.glob("**/task.json")):
        task_id = json.loads(path.read_text(encoding="utf-8"))["task_id"]
        assert task_id not in manifests
        manifests[task_id] = path
    return manifests


def test_world_catalog_is_closed_implementation_neutral_and_mechanical():
    raw = json.loads(RUNTIME_CAPABILITY_CATALOG_PATH.read_text(encoding="utf-8"))
    catalog = load_runtime_capability_catalog()

    assert set(raw) == {"schema_id", "provider_roles", "capabilities"}
    assert catalog.schema_id == RUNTIME_CAPABILITY_CATALOG_SCHEMA_ID
    assert catalog.provider_roles == RUNTIME_PROVIDER_ROLES
    assert catalog.capability_ids == CATALOG_CAPABILITIES
    assert {
        capability.capability_id: capability.required_provider_roles
        for capability in catalog.capabilities
    } == EXPECTED_ROLE_BINDINGS
    assert all(
        set(row) == {"id", "required_provider_roles", "description"}
        for row in raw["capabilities"]
    )
    serialized = json.dumps(raw, ensure_ascii=False).lower()
    assert "harbor" not in serialized
    assert "claude" not in serialized
    assert "manual" not in serialized


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("root_object", "must contain exactly"),
        ("schema_string", "unsupported.*schema identity"),
        ("provider_roles_list", "provider_roles must equal"),
        ("provider_role_string", "provider_roles must equal"),
        ("capabilities_list", "capabilities must be a non-empty list"),
        ("capability_object", "must contain exactly id"),
        ("required_roles_list", "required_provider_roles must be a non-empty list"),
        ("required_role_string", "required_provider_roles must contain strings"),
        ("capability_id_string", "must be a non-empty canonical string"),
    ],
)
def test_catalog_loader_rejects_builtin_subclasses(monkeypatch, mutation, message):
    raw = json.loads(RUNTIME_CAPABILITY_CATALOG_PATH.read_text(encoding="utf-8"))
    if mutation == "root_object":
        raw = _DictSubclass(raw)
    elif mutation == "schema_string":
        raw["schema_id"] = _StringSubclass(raw["schema_id"])
    elif mutation == "provider_roles_list":
        raw["provider_roles"] = _ListSubclass(raw["provider_roles"])
    elif mutation == "provider_role_string":
        raw["provider_roles"][0] = _StringSubclass(raw["provider_roles"][0])
    elif mutation == "capabilities_list":
        raw["capabilities"] = _ListSubclass(raw["capabilities"])
    elif mutation == "capability_object":
        raw["capabilities"][0] = _DictSubclass(raw["capabilities"][0])
    elif mutation == "required_roles_list":
        roles = raw["capabilities"][0]["required_provider_roles"]
        raw["capabilities"][0]["required_provider_roles"] = _ListSubclass(roles)
    elif mutation == "required_role_string":
        roles = raw["capabilities"][0]["required_provider_roles"]
        roles[0] = _StringSubclass(roles[0])
    elif mutation == "capability_id_string":
        capability_id = raw["capabilities"][0]["id"]
        raw["capabilities"][0]["id"] = _StringSubclass(capability_id)
    else:
        raise AssertionError(mutation)

    monkeypatch.setattr(
        runtime_capability_contract.json,
        "loads",
        lambda *_args, **_kwargs: raw,
    )
    with pytest.raises(RuntimeCapabilityContractError, match=message):
        load_runtime_capability_catalog()


def test_maintained_tasks_declare_only_their_canonical_capability_subset():
    manifests = _maintained_task_manifests()
    assert set(manifests) == {
        "living-visa-material-correction-hybrid-client",
        "living-visa-material-correction-personal-life",
        "living-visa-material-correction-real-client",
        "living-dining-change-hybrid-client",
        "living-dining-change-personal-life",
        "living-dining-change-real-client",
        "living-calendar-reconcile-hybrid-client",
        "living-calendar-reconcile-personal-life",
        "living-calendar-reconcile-real-client",
        "visa-material-correction-shanghai-v1",
        "visa-material-correction-shanghai-v2",
    }
    for path in manifests.values():
        value = json.loads(path.read_text())
        assert value["agent_runtime"]["required_capabilities"] == [
            "model.service.shared",
            "agent.final_message.explicit",
        ]
        _validate_agent_runtime(value["agent_runtime"])


def test_task_capability_profiles_follow_authored_mechanisms():
    manifests = _maintained_task_manifests()
    for manifest_path in manifests.values():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["agent_runtime"]["required_capabilities"] == [
            "model.service.shared",
            "agent.final_message.explicit",
        ]


@pytest.mark.parametrize(
    ("runtime", "message"),
    [
        (
            _DictSubclass(
                working_directory="Documents",
                allow_internet=False,
                required_capabilities=list(IMMEDIATE_CAPABILITIES),
            ),
            "agent_runtime must be an object",
        ),
        (
            {
                "working_directory": _StringSubclass("Documents"),
                "allow_internet": False,
                "required_capabilities": list(IMMEDIATE_CAPABILITIES),
            },
            "working_directory must be a string",
        ),
        (
            {
                "working_directory": "Documents",
                "allow_internet": False,
                "required_capabilities": _ListSubclass(IMMEDIATE_CAPABILITIES),
            },
            "required_capabilities must be a list",
        ),
        (
            {
                "working_directory": "Documents",
                "allow_internet": False,
                "required_capabilities": [
                    _StringSubclass(IMMEDIATE_CAPABILITIES[0]),
                    *IMMEDIATE_CAPABILITIES[1:],
                ],
            },
            "must be a non-empty canonical string",
        ),
    ],
)
def test_agent_runtime_requires_exact_builtin_types(runtime, message):
    with pytest.raises(AppPackageError, match=message):
        _validate_agent_runtime(runtime)


def test_catalog_rejects_noncanonical_or_unknown_provider_role_bindings(tmp_path):
    raw = json.loads(RUNTIME_CAPABILITY_CATALOG_PATH.read_text(encoding="utf-8"))
    path = tmp_path / "catalog.json"
    raw["capabilities"][0]["required_provider_roles"] = [
        "environment",
        "agent",
    ]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(
        RuntimeCapabilityContractError, match="known roles in canonical order"
    ):
        load_runtime_capability_catalog(path)

    raw["capabilities"][0]["required_provider_roles"] = ["agent", "vendor"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(
        RuntimeCapabilityContractError, match="known roles in canonical order"
    ):
        load_runtime_capability_catalog(path)


def test_interface_profiles_are_disjoint_on_the_app_surface():
    """A trial exposes one product surface, so the two profiles cannot overlap.

    Offering both would hand the agent a structured shortcut past the GUI it is
    supposed to be operating, which is the whole reason the surfaces are split.
    """
    gui = set(runtime_capability_contract.interface_profile("gui"))
    cli = set(runtime_capability_contract.interface_profile("cli"))

    assert "app.gui" in gui and "app.mcp" not in gui
    assert "app.mcp" in cli and "app.gui" not in cli
    # The desktop belongs to gui alone; the shell and ordinary time belong to both.
    assert "computer.cua" in gui and "computer.cua" not in cli
    assert {"computer.shell", "time.ordinary_sleep"} <= gui & cli


@pytest.mark.parametrize(
    ("interfaces", "message"),
    [
        ([], "must be a non-empty list"),
        ("gui", "must be a non-empty list"),
        (["gui", "gui"], "unique interface strings"),
        (["tui"], "canonical subset"),
        (["cli", "gui"], "canonical subset"),
    ],
)
def test_supported_interfaces_fails_closed(interfaces, message):
    with pytest.raises(RuntimeCapabilityContractError, match=message):
        runtime_capability_contract.validate_app_interfaces(interfaces)


def test_a_task_cannot_restate_an_interface_owned_capability():
    """Fail-closed counter-case: the dangerous case is disagreement, not repetition.

    A task naming computer.cua would look satisfiable while a cli trial ran it,
    and then there would be no desktop. Rejecting the restatement outright means
    the interface is the single source of truth for what a surface provides.
    """
    runtime = {
        "working_directory": "Documents",
        "allow_internet": False,
        "required_capabilities": ["computer.cua", "agent.final_message.explicit"],
    }

    with pytest.raises(AppPackageError, match="must not restate"):
        _validate_agent_runtime(runtime)


def test_an_unknown_interface_has_no_profile():
    with pytest.raises(RuntimeCapabilityContractError, match="unknown interaction"):
        runtime_capability_contract.interface_profile("tui")


def test_composing_capabilities_stays_in_catalog_order():
    composed = runtime_capability_contract.compose_runtime_capabilities(
        required_capabilities=["agent.final_message.explicit", "user.ask.sync"],
        interfaces=["cli"],
    )
    catalog_ids = load_runtime_capability_catalog().capability_ids

    assert composed == [row for row in catalog_ids if row in set(composed)]
    assert set(composed) == {
        "computer.shell",
        "time.ordinary_sleep",
        "user.ask.sync",
        "agent.final_message.explicit",
        "app.mcp",
    }


def test_every_maintained_task_declares_its_current_interface_profile():
    for manifest_path in _maintained_task_manifests().values():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert "supported_interfaces" not in manifest["agent_runtime"]
        for app in manifest["apps"]:
            assert runtime_capability_contract.validate_app_interfaces(
                app["interfaces"]
            )
        selected = {name for app in manifest["apps"] for name in app["interfaces"]}
        assert selected == {"gui"}
