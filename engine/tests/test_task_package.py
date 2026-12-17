import json
import shutil
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import (
    AppPackageError,
    load_app_package,
)
from lifeworld.task_package.runtime_capabilities import (
    load_runtime_capability_catalog,
)
from lifeworld.worldgen import Persona

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_CAPABILITY_IDS = list(load_runtime_capability_catalog().capability_ids)
# The widest demo declares every capability the catalog offers except
# trajectory.sync: no evaluation scores the trajectory, so requiring it would
# make a runtime demand the verifier never reads.
# What the broadest Task states: every catalog capability except the ones no
# Task may name -- the trajectory (nothing scores on it) and everything the
# interface profile owns, which follows from the surface rather than the Task.
_INTERFACE_OWNED_CAPABILITIES = {
    "computer.cua",
    "computer.shell",
    "time.ordinary_sleep",
    "app.gui",
    "app.mcp",
}
FULLY_EXERCISED_RUNTIME_CAPABILITIES = [
    row
    for row in RUNTIME_CAPABILITY_IDS
    if row != "trajectory.sync" and row not in _INTERFACE_OWNED_CAPABILITIES
]
# A Task states only what it intrinsically needs. The desktop, the shell and
# ordinary sleep follow from whichever product surface the trial runs, so they
# come from the World-owned interface profile and no Task names them.
IMMEDIATE_RUNTIME_CAPABILITIES = [
    "user.ask.sync",
    "model.service.shared",
    "agent.final_message.explicit",
]
LONG_HORIZON_RUNTIME_CAPABILITIES = [
    "model.service.shared",
    "agent.final_message.explicit",
]


def test_app_package_schema_is_closed_and_projects_current_contract(tmp_path):
    source = ROOT / "packages" / "app" / "living-notes" / "1.0.0"
    package_root = tmp_path / "metadata-weather"
    shutil.copytree(source, package_root)
    manifest_path = package_root / "app.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["operator_scope"] = {"organizations": ["community-office"]}
    manifest["provider_scope"] = {"districts": ["hailan"]}
    manifest["data_contract"] = {"collections": ["notices"]}
    manifest["data_requirements"] = {"required": ["notices"]}
    manifest["ui"] = {"navigation": "notices"}
    manifest["organization_contract"] = {"operator": "community-office"}
    manifest["integration_requirements"] = ["notifications"]
    manifest["permissions_note"] = "No additional permissions."
    manifest["interaction"]["operations"][0]["provider_scope"] = {
        "districts": ["hailan"]
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    package = load_app_package(package_root)
    assert package.public_dict()["provider_scope"] == {"districts": ["hailan"]}
    assert package.private_dict()["organization_contract"] == {
        "operator": "community-office"
    }
    assert package.interaction.public_dict()["operations"][0]["provider_scope"] == {
        "districts": ["hailan"]
    }

    manifest["schema_version"] = "legacy"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(AppPackageError, match="unknown App Package fields"):
        load_app_package(package_root)


def test_app_and_persona_authoring_have_one_current_json_format(tmp_path):
    app_root = tmp_path / "yaml-app"
    app_root.mkdir()
    (app_root / "app.yaml").write_text("schema_id: lifeworld.app-package\n")
    with pytest.raises(AppPackageError, match="has no app.json"):
        load_app_package(app_root)

    persona_path = tmp_path / "persona.yaml"
    persona_path.write_text("persona_id: person:test\n")
    with pytest.raises(ValueError, match="current JSON format"):
        Persona.load(persona_path)


@pytest.mark.parametrize(
    ("interfaces", "message"),
    [
        (None, "must declare supported_interfaces"),
        ([], "must be a non-empty list"),
        ("gui", "must be a non-empty list"),
        (["gui", "gui"], "cannot contain duplicates"),
        (["tui"], "unknown interfaces"),
        (["cli", "gui"], "canonical interface order"),
    ],
)
def test_app_supported_interfaces_fails_closed(tmp_path, interfaces, message):
    """An App must say which product surfaces it can be operated through.

    Both surfaces are built from the same declared operations, so an App normally
    supports both. Leaving it unstated is not a harmless default: a task could
    then select an interface the App has no way to expose, and the agent would be
    told to use a product it cannot reach.
    """
    source = ROOT / "packages" / "app" / "living-notes" / "1.0.0"
    package_root = tmp_path / "community-notices"
    shutil.copytree(source, package_root)
    manifest_path = package_root / "app.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if interfaces is None:
        manifest.pop("supported_interfaces")
    else:
        manifest["supported_interfaces"] = interfaces
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(AppPackageError, match=message):
        load_app_package(package_root)


@pytest.mark.parametrize("seconds", [0, -1, True, "18000", 1.5, None])
def test_task_execution_budget_rejects_invalid_values(seconds):
    from lifeworld.task_package.compiler import _validate_agent_runtime

    with pytest.raises(AppPackageError, match="timeout_sec"):
        _validate_agent_runtime(
            {
                "working_directory": "Documents",
                "allow_internet": False,
                "required_capabilities": [],
                "timeout_sec": seconds,
            }
        )
