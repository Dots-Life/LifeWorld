"""Prepare declared development samples using the normal dataset publisher.

Sample artifacts live beside one immutable build, outside its installed Python
project. Only the private World and Task copies select them. Paths are runtime
configuration; data identity remains the ordinary dataset lock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.datasets.artifacts import LoadedDataset, load_artifact, publish_dataset, resolve_dataset, snapshot_artifact
from lifeworld.datasets.plan import normalize_overlay_operations
from lifeworld.datasets.schema import parse_reference, validate_manifest
from .packaging import PackageBuildError, write_json


def _object(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PackageBuildError(f"{path}: {error}", stage="sample-data") from error
    if not isinstance(value, dict):
        raise PackageBuildError(f"{path}: expected a JSON object", stage="sample-data")
    return value


def _overlay(path: Path) -> list[dict]:
    value = _object(path)
    if set(value) != {"schema_id", "engine_version", "operations"} or (
        value["schema_id"] != "lifeworld.task-data-overlay"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise PackageBuildError(
            f"{path}: expected the current Task data overlay", stage="sample-data"
        )
    return normalize_overlay_operations(value["operations"])


@dataclass
class PreviewData:
    artifacts: dict[str, LoadedDataset] = field(default_factory=dict)
    dependencies: dict[str, LoadedDataset] = field(default_factory=dict)
    operations: list[dict] = field(default_factory=list)
    snapshots: dict[str, LoadedDataset] | None = None

    @property
    def bindings(self) -> dict[str, str]:
        values = self.artifacts if self.snapshots is None else self.snapshots
        return {artifact.ref: str(artifact.root) for artifact in values.values()}

    def freeze_selected(self, locks: list[dict], output: Path) -> None:
        bindings = self.bindings
        selected = {}
        for lock in locks:
            reference = lock["ref"]
            artifact = (load_artifact(bindings[reference], expected_digest=lock["artifact_digest"])
                        if reference in bindings else resolve_dataset(reference, expected_digest=lock["artifact_digest"]))
            if artifact.lock() != lock or reference in selected:
                raise PackageBuildError("Dataset differs from compiled world lock: " + reference, stage="dataset-snapshot")
            selected[reference] = snapshot_artifact(artifact, output)
        self.snapshots = selected

    def summary(self) -> dict:
        return {
            "datasets": [
                {
                    **artifact.lock(),
                    "tables": {
                        name: table["row_count"]
                        for name, table in artifact.tables.items()
                    },
                    "asset_count": len(artifact.manifest["assets"]),
                    "asset_bytes": sum(
                        (artifact.root / asset["path"]).stat().st_size
                        for asset in artifact.manifest["assets"].values()
                    ),
                    "database_bytes": (
                        artifact.root / artifact.manifest["database"]["path"]
                    )
                    .stat()
                    .st_size,
                }
                for artifact in self.artifacts.values()
            ],
            "overlay_operations": len(self.operations),
        }

    def apply(self, task_source: Path, registry: Path, task: dict) -> None:
        if self.artifacts:
            # The registry is a build-owned copy. Validate before modifying its
            # selected World; no caller-wide environment or shared source edits.
            from lifeworld.task_package.content_packages import (
                load_content_package_directory,
            )

            reference = task["world"]["ref"]
            scheme, separator, identity = reference.partition("://")
            package_id, at, version = identity.partition("@")
            directory = (registry / "world" / package_id / version).resolve()
            if (
                scheme != "world"
                or not separator
                or not at
                or not directory.is_relative_to(registry.resolve())
            ):
                raise PackageBuildError(
                    f"Invalid preview World: {reference}", stage="sample-data"
                )
            world = load_content_package_directory(directory, reference=reference)
            manifest = dict(world.manifest)
            selected = {
                parse_reference(item["ref"])[0]: item["ref"]
                for item in manifest.get("datasets", [])
            }
            for dataset_id, artifact in self.artifacts.items():
                selected[dataset_id] = artifact.ref
            for reference in self.dependencies:
                dataset_id, _revision = parse_reference(reference)
                if dataset_id in selected and selected[dataset_id] != reference:
                    raise PackageBuildError(
                        f"Sample dependency {reference} conflicts with selected {selected[dataset_id]}",
                        stage="sample-data",
                    )
                selected[dataset_id] = reference
            manifest["datasets"] = [
                {"ref": reference} for reference in selected.values()
            ]
            write_json(directory / "package.json", manifest)
        if self.operations:
            operations = []
            if task.get("data_overlay"):
                path = (task_source / task["data_overlay"]).resolve()
                if not path.is_relative_to(task_source.resolve()):
                    raise PackageBuildError(
                        "Task data overlay must stay inside its task",
                        stage="sample-data",
                    )
                operations = _overlay(path)
            merged = "development-data-overlay.json"
            # Do not overwrite an unrelated template file with a reserved name.
            target = task_source / merged
            if target.exists() and task.get("data_overlay") != merged:
                raise PackageBuildError(
                    f"Preview template already contains {merged}", stage="sample-data"
                )
            write_json(
                target,
                {
                    "schema_id": "lifeworld.task-data-overlay",
                    "engine_version": ENGINE_VERSION,
                    "operations": operations + self.operations,
                },
            )
            task["data_overlay"] = merged


def prepare_preview_data(
    project: Path,
    output: Path,
    *,
    dataset_sources: tuple[Path, ...] | None = None,
    overlay_sources: tuple[Path, ...] | None = None,
) -> PreviewData:
    result = PreviewData()
    if dataset_sources is None or overlay_sources is None:
        raise PackageBuildError(
            "Assembly must explicitly select datasets and overlays", stage="sample-data"
        )
    for selected in overlay_sources:
        result.operations.extend(_overlay(selected))
    sources: dict[str, tuple[Path, dict]] = {}
    for path in dataset_sources:
        manifest = validate_manifest(_object(path / "dataset.json"))
        dataset_id = manifest["dataset_id"]
        if path.name != dataset_id:
            raise PackageBuildError(
                f"{path}: directory name must match dataset_id={dataset_id}",
                stage="sample-data",
            )
        if dataset_id in sources:
            raise PackageBuildError(
                f"Multiple sources select dataset {dataset_id}", stage="sample-data"
            )
        sources[dataset_id] = (path, manifest)
    visiting: set[str] = set()
    resolving: set[str] = set()

    def dependency_artifact(dependency: dict) -> LoadedDataset:
        ref = dependency["ref"]
        if ref in resolving:
            raise PackageBuildError(
                f"Sample dependency cycle at {ref}", stage="sample-data"
            )
        resolving.add(ref)
        dep_id, dep_revision = parse_reference(ref)
        if dep_id in sources:
            if sources[dep_id][1]["revision"] != dep_revision:
                raise PackageBuildError(
                    f"Sample dependency revision differs from supplied {ref}",
                    stage="sample-data",
                )
            artifact = publish(dep_id)
        elif ref in result.dependencies:
            artifact = result.dependencies[ref]
        else:
            artifact = resolve_dataset(
                ref, expected_digest=dependency["artifact_digest"]
            )
        if artifact.artifact_digest != dependency["artifact_digest"]:
            raise PackageBuildError(
                f"Sample dependency digest differs from {ref}", stage="sample-data"
            )
        # A sample may depend on a formal dataset which itself depends on other
        # formal releases. The private World must select the entire pinned set.
        for nested in artifact.manifest.get("dependencies", []):
            dependency_artifact(nested)
        result.dependencies[ref] = artifact
        resolving.remove(ref)
        return artifact

    def publish(dataset_id: str) -> LoadedDataset:
        if dataset_id in result.artifacts:
            return result.artifacts[dataset_id]
        if dataset_id in visiting:
            raise PackageBuildError(
                f"Sample dependency cycle at {dataset_id}", stage="sample-data"
            )
        visiting.add(dataset_id)
        source, manifest = sources[dataset_id]
        dependencies: dict[str, LoadedDataset] = {}
        for dependency in manifest.get("dependencies", []):
            dependencies[dependency["ref"]] = dependency_artifact(dependency)
        artifact = publish_dataset(
            source, output / "sample-data", dependency_artifacts=dependencies
        )
        result.artifacts[dataset_id] = artifact
        visiting.remove(dataset_id)
        with (output / "sample-data.log").open("a", encoding="utf-8") as log:
            log.write(
                json.dumps(
                    {
                        "status": "published",
                        **artifact.lock(),
                        "tables": {
                            name: table["row_count"]
                            for name, table in artifact.tables.items()
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        return artifact

    for dataset_id in sources:
        publish(dataset_id)
    return result
