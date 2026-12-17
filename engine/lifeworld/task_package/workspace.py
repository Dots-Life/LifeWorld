"""Task-free personal environments, compiled by the shared package machinery."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.events import ENGINE_VERSION
from lifeworld.kernel.projection_safety import strip_engine_internal_projection
from .environment import ResolvedEnvironment
from .input_contract import _exact_fields, _strict_string
from .preflight import read_json, validate_initial_fact_selection

WORKSPACE_SCHEMA_ID = "lifeworld.workspace-spec"
SOURCE_FIELDS = {
    "schema_id",
    "engine_version",
    "projection",
    "workspace_id",
    "release_id",
    "version",
    "metadata",
    "world",
    "geography",
    "persona",
    "organizations",
    "components",
    "initial_facts",
    "organization_selection",
    "actors",
    "apps",
    "environment_overlay",
    "opening",
    "data_overlay",
    "agent_runtime",
    "filesystem",
    "desktop",
}
ENGINE_FIELDS = {
    "schema_id",
    "engine_version",
    "projection",
    "workspace_id",
    "release_id",
    "version",
    "metadata",
    "persona",
    "world",
    "geography",
    "desktop",
    "world_data",
    "packages",
    "actors",
    "data_plan",
    "assembly",
    "opening",
    "organization_processes",
    "app_interfaces",
    "python_plugins",
    "apps",
}


def _workspace_metadata_projection(value):
    if not isinstance(value, dict):
        raise AppPackageError("Workspace metadata must be an object")
    _exact_fields(value, {"purpose", "world_data_purpose"}, label="Workspace metadata")
    return {
        key: _strict_string(item, label=f"metadata.{key}")
        for key, item in value.items()
    }


def _identity(value):
    from lifeworld.core.package_identity import valid_package_id

    workspace_id = value.get("workspace_id")
    if not isinstance(workspace_id, str) or not re.fullmatch(
        r"workspace-[a-z0-9][a-z0-9-]{0,95}", workspace_id
    ):
        raise AppPackageError("Workspace requires its controller-issued identity")
    if not valid_package_id(value.get("release_id")):
        raise AppPackageError("Workspace release_id must name its sealed template")
    version = value.get("version")
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]+(?:\.[0-9]+)*(?:[-+][a-zA-Z0-9.-]+)?", version
    ):
        raise AppPackageError("Workspace requires an explicit content version")
    if value.get("engine_version") != ENGINE_VERSION:
        raise AppPackageError("Workspace requires the current project format")
    return {
        "workspace_id": workspace_id,
        "release_id": value["release_id"],
        "version": version,
    }


@dataclass(frozen=True)
class CompiledWorkspace:
    root: Path
    engine: Path
    client: Path
    lockfile: Path


@dataclass(frozen=True)
class ResolvedWorkspaceSpec(ResolvedEnvironment):
    workspace_id: str
    schema_id: str = WORKSPACE_SCHEMA_ID

    @property
    def assembly_id(self) -> str:
        return self.workspace_id

    def engine_projection(self):
        return {
            "schema_id": self.schema_id,
            "engine_version": ENGINE_VERSION,
            "projection": "engine",
            "workspace_id": self.workspace_id,
            **self.engine_fields(),
        }

    def client_projection(self):
        return strip_engine_internal_projection(
            {
                "schema_id": self.schema_id,
                "engine_version": ENGINE_VERSION,
                "projection": "client",
                "workspace_id": self.workspace_id,
                "desktop": deepcopy(self.desktop),
                "apps": [
                    {
                        **row.package.public_dict(),
                        "interfaces": list(row.interfaces),
                        "gui_client": deepcopy(row.gui_client),
                    }
                    for row in self.apps
                ],
            }
        )

    def lock_projection(self):
        if self.agent_runtime is None:
            raise AppPackageError("Workspace Engine bundle has no controller runtime")
        from lifeworld.composition.values import digest

        return {
            "schema_id": self.schema_id,
            "engine_version": ENGINE_VERSION,
            "projection": "lock",
            "workspace_id": self.workspace_id,
            "release_id": self.release_id,
            "version": self.version,
            "environment_digest": digest(self.engine_projection()),
            "agent_runtime": deepcopy(self.agent_runtime),
            "filesystem": self.agent_filesystem.lock_dict(),
            "packages": deepcopy(self.package_lock),
            "apps": [row.lock_dict() for row in self.apps],
            "native_software": deepcopy(list(self.native_software)),
        }

    def materialize(self, output_root):
        root = Path(output_root).resolve()
        root.mkdir(parents=True, exist_ok=False)
        engine, client = root / "engine", root / "client"
        engine.mkdir()
        client.mkdir()
        self.materialize_assets(engine, client)
        for target, value in [
            (engine / "workspace.json", self.engine_projection()),
            (client / "workspace.json", self.client_projection()),
            (root / "workspace.lock.json", self.lock_projection()),
        ]:
            target.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        return CompiledWorkspace(root, engine, client, root / "workspace.lock.json")


def compile_workspace_spec(source_root):
    from .compiler import compile_environment_fields

    root = Path(source_root).resolve()
    value = read_json(root / "workspace.json")
    if type(value) is not dict:
        raise AppPackageError("Workspace source must be an object")
    _exact_fields(value, SOURCE_FIELDS, label="Workspace source")
    if (
        value.get("schema_id") != WORKSPACE_SCHEMA_ID
        or value.get("projection") != "authoring"
    ):
        raise AppPackageError("Workspace source requires its authoring discriminator")
    identity = _identity(value)
    validate_initial_fact_selection(value.get("initial_facts", []))
    metadata = _workspace_metadata_projection(value.get("metadata"))
    environment, _, _ = compile_environment_fields(
        root,
        value,
        overlay_field="environment_overlay",
        filesystem_field="filesystem",
        entries_field="entries",
    )
    return ResolvedWorkspaceSpec(**environment, **identity, metadata=metadata)


def load_workspace_runtime(bundle_root):
    from .compiler import load_environment_fields

    root = Path(bundle_root).resolve()
    value = read_json(root / "workspace.json")
    if type(value) is not dict:
        raise AppPackageError("Workspace Engine bundle must be an object")
    _exact_fields(value, ENGINE_FIELDS, label="Workspace Engine bundle")
    if (
        value.get("schema_id") != WORKSPACE_SCHEMA_ID
        or value.get("projection") != "engine"
    ):
        raise AppPackageError(
            "Workspace Engine bundle requires its engine discriminator"
        )
    identity = _identity(value)
    environment = load_environment_fields(root, value)
    if set(environment["package_lock"]) & {
        "evaluation_mode",
        "verifier_runner_ref",
        "development_smoke_fixture_ref",
    }:
        raise AppPackageError("Workspace lock cannot carry a Task evaluation contract")
    return ResolvedWorkspaceSpec(
        **environment,
        **identity,
        metadata=_workspace_metadata_projection(value.get("metadata")),
    )


def build_workspace_runtime(source_root, output_root):
    """Materialize an environment for Harbor without a Task, instruction or scorer."""
    from .environment import controller_projection
    from lifeworld.datasets.artifacts import resolve_dataset

    spec = compile_workspace_spec(source_root)
    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=False)
    bundles = spec.materialize(root / "compiled")
    environment = root / "environment"
    environment.mkdir()
    bundles.engine.rename(environment / "lifeworld-engine")
    (bundles.client / "filesystem").rename(environment / "lifeworld-agent-files")
    filesystem = read_json(environment / "lifeworld-agent-files/manifest.json")
    controller = controller_projection(spec, filesystem)
    (root / ".lifeworld-controller.json").write_text(
        json.dumps(controller, ensure_ascii=False, indent=2) + "\n"
    )
    bundles.lockfile.rename(root / "workspace.lock.json")
    # Public clients are installed from the Engine's sealed app metadata; the
    # duplicate authoring delivery tree is not another runtime owner.
    shutil.rmtree(bundles.root)
    dataset_bindings = {}
    for lock in spec.data_plan["datasets"]:
        dataset = resolve_dataset(lock["ref"], expected_digest=lock["artifact_digest"])
        dataset_bindings[lock["ref"]] = {
            "controller_path": str(dataset.root),
            "host_path": str(dataset.root),
        }
    runtime = {
        "schema_id": "lifeworld.workspace-runtime",
        "engine_version": ENGINE_VERSION,
        "workspace_id": spec.workspace_id,
        "dataset_bindings": dataset_bindings,
        "environment": {
            "allow_internet": spec.agent_runtime["allow_internet"],
            "mcp_servers": spec.mcp_servers(),
            "env": {
                "LIFEWORLD_WORKSPACE_SPEC": "/task/lifeworld-engine",
                "LIFEWORLD_DESKTOP_APPS": json.dumps(
                    spec.desktop_apps(), ensure_ascii=False
                ),
                "LIFEWORLD_TIMEZONE": spec.desktop["timezone"],
            },
        },
        "working_directory": controller["guest_runtime"]["working_directory"],
        "run_timeout_sec": spec.agent_runtime["timeout_sec"],
    }
    (root / "workspace-runtime.json").write_text(
        json.dumps(runtime, ensure_ascii=False, indent=2) + "\n"
    )
    return spec
