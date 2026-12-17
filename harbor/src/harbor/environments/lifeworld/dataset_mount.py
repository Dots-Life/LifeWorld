"""Mount Engine-published immutable datasets shared with the cluster nodes.

Harbor validates artifact identity using metadata only. The Engine-owned init
check validates actual database and attachment bytes through the runtime API.
Neither the files nor their controller paths belong in an agent or task upload.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any


_ENGINE_VERSION = "lifeworld-v2.7"
_REFERENCE = re.compile(
    r"dataset://([a-z0-9][a-z0-9._-]*)@([a-zA-Z0-9][a-zA-Z0-9._-]*)"
)
_DIGEST = re.compile(r"[0-9a-f]{64}")
DATASET_MOUNT_PATH = "/datasets"
DATASET_BINDINGS_MOUNT_PATH = "/dataset-bindings"

# Runs inside the same Engine image as the world. Dataset semantics, integrity,
# SQLite schemas and asset validation remain owned by Engine, not duplicated in
# Harbor. It runs only after the separate Task artifact has been materialized.
DATASET_VERIFY_INIT = r"""
import json, sys
from pathlib import Path
from lifeworld.datasets.artifacts import resolve_dataset
projection = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
locks = projection["data_plan"]["datasets"]
for lock in locks:
    artifact = resolve_dataset(lock["ref"], expected_digest=lock["artifact_digest"])
    if artifact.lock() != lock:
        raise RuntimeError("Dataset lock identity differs from the selected world: " + lock["ref"])
    print(json.dumps({"dataset": lock["ref"], "status": "verified", "artifact_digest": artifact.artifact_digest}), flush=True)
print(json.dumps({"status": "datasets_ready", "dataset_count": len(locks)}), flush=True)
"""


class DatasetMountError(ValueError):
    """An owned configuration or pinned artifact error before the world starts."""


def _absolute_directory(value: Any, name: str) -> str:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise DatasetMountError(f"{name} must name an absolute dataset directory")
    path = PurePosixPath(str(value))
    if not path.is_absolute() or ".." in path.parts or path == PurePosixPath("/"):
        raise DatasetMountError(
            f"{name} must name a dedicated absolute dataset directory"
        )
    return str(path)


@dataclass(frozen=True)
class DatasetArtifactBinding:
    reference: str
    controller_path: Path
    host_path: str


@dataclass(frozen=True)
class DatasetMountConfig:
    controller_root: Path | None = None
    host_path: str | None = None
    bindings: tuple[DatasetArtifactBinding, ...] = ()

    @classmethod
    def from_kwargs(cls, kwargs: dict[str, Any]) -> DatasetMountConfig | None:
        root = kwargs.get("engine_dataset_root")
        node_root = kwargs.get("engine_dataset_host_path")
        controller = None
        host_path = None
        if root is None:
            if node_root is not None:
                raise DatasetMountError(
                    "engine_dataset_host_path requires engine_dataset_root"
                )
        else:
            controller = Path(
                _absolute_directory(root, "engine_dataset_root")
            ).resolve()
            host_path = _absolute_directory(
                str(controller) if node_root is None else node_root,
                "engine_dataset_host_path",
            )
        values = kwargs.get("engine_dataset_bindings", {})
        if not isinstance(values, dict):
            raise DatasetMountError(
                "engine_dataset_bindings must be an object keyed by dataset ref"
            )
        bindings = []
        for reference, value in values.items():
            if not isinstance(reference, str) or not _REFERENCE.fullmatch(reference):
                raise DatasetMountError(
                    f"Invalid dataset binding reference: {reference}"
                )
            if (
                not isinstance(value, dict)
                or "controller_path" not in value
                or set(value) - {"controller_path", "host_path"}
            ):
                raise DatasetMountError(
                    f"Dataset binding {reference} requires controller_path and optional host_path"
                )
            path = Path(
                _absolute_directory(
                    value["controller_path"],
                    f"engine_dataset_bindings[{reference}].controller_path",
                )
            ).resolve()
            binding_host = _absolute_directory(
                value.get("host_path", str(path)),
                f"engine_dataset_bindings[{reference}].host_path",
            )
            bindings.append(DatasetArtifactBinding(reference, path, binding_host))
        if controller is None and not bindings:
            return None
        return cls(
            controller,
            host_path,
            tuple(sorted(bindings, key=lambda item: item.reference)),
        )


@dataclass(frozen=True)
class DatasetMountVolume:
    name: str
    host_path: str
    mount_path: str


@dataclass(frozen=True)
class PreparedDatasetMount:
    config: DatasetMountConfig
    task_json_path: str
    dataset_count: int
    volumes: tuple[DatasetMountVolume, ...]
    bindings: dict[str, str]

    @property
    def environment(self) -> dict[str, str]:
        # With bindings only, /datasets is deliberately unmounted. Selected
        # bindings resolve directly and no image-local default library is used.
        return {
            "LIFEWORLD_DATASET_ROOT": DATASET_MOUNT_PATH,
            "LIFEWORLD_DATASET_BINDINGS": json.dumps(self.bindings, sort_keys=True),
        }


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DatasetMountError(f"Dataset metadata contains duplicate field {key}")
        result[key] = value
    return result


def _read_json(raw: bytes, label: str) -> Any:
    def invalid_constant(value):
        raise DatasetMountError(f"{label} contains invalid JSON number {value}")

    try:
        return json.loads(
            raw, object_pairs_hook=_object_pairs, parse_constant=invalid_constant
        )
    except (ValueError, UnicodeError) as error:
        raise DatasetMountError(f"Invalid {label}: {error}") from error


def _required_file(root: Path, relative: Any) -> Path:
    if not isinstance(relative, str) or not relative:
        raise DatasetMountError("Dataset artifact declares an invalid file path")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or "\\" in relative:
        raise DatasetMountError(f"Dataset file must be inside its artifact: {relative}")
    target = (root / relative).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise DatasetMountError(
            f"Published dataset file is missing or outside its artifact: {relative}"
        )
    return target


def _validate_lock(lock: Any) -> tuple[str, str]:
    if not isinstance(lock, dict) or set(lock) != {
        "ref",
        "artifact_digest",
        "source_digest",
    }:
        raise DatasetMountError(
            "Dataset selection requires ref, artifact_digest and source_digest"
        )
    reference = lock["ref"]
    match = _REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
    if match is None:
        raise DatasetMountError(f"Invalid dataset reference: {reference}")
    for key in ("artifact_digest", "source_digest"):
        if not isinstance(lock[key], str) or not _DIGEST.fullmatch(lock[key]):
            raise DatasetMountError(f"Dataset lock {key} must be SHA256")
    dataset_id, revision = match.groups()
    return dataset_id, revision


def _validate_metadata(directory: Path, lock: dict[str, Any]) -> None:
    dataset_id, revision = _validate_lock(lock)
    reference = lock["ref"]
    manifest_file = _required_file(directory, "artifact.json")
    raw = manifest_file.read_bytes()
    # Engine load_artifact hashes the exact published manifest file bytes.
    if hashlib.sha256(raw).hexdigest() != lock["artifact_digest"]:
        raise DatasetMountError(
            f"Dataset artifact digest differs from its world lock: {reference}"
        )
    manifest = _read_json(raw, f"dataset artifact {reference}")
    if not isinstance(manifest, dict) or (
        manifest.get("schema_id"),
        manifest.get("engine_version"),
        manifest.get("dataset_id"),
        manifest.get("revision"),
        manifest.get("ref"),
        manifest.get("source_digest"),
    ) != (
        "lifeworld.dataset-artifact",
        _ENGINE_VERSION,
        dataset_id,
        revision,
        reference,
        lock["source_digest"],
    ):
        raise DatasetMountError(
            f"Dataset metadata identity differs from its world lock: {reference}"
        )
    database, assets = manifest.get("database"), manifest.get("assets")
    if (
        not isinstance(database, dict)
        or database.get("path") != "data.sqlite"
        or not isinstance(assets, dict)
    ):
        raise DatasetMountError(
            f"Invalid published dataset file inventory: {reference}"
        )
    for file in [database, *assets.values()]:
        if (
            not isinstance(file, dict)
            or not isinstance(file.get("sha256"), str)
            or not _DIGEST.fullmatch(file["sha256"])
        ):
            raise DatasetMountError(
                f"Invalid published dataset file digest: {reference}"
            )
        _required_file(directory, file.get("path"))


def prepare_dataset_mount(
    environment_dir: Path,
    task_package: str | None,
    config: DatasetMountConfig | None,
    *,
    manifest_filename: str = "task.json",
) -> PreparedDatasetMount | None:
    """Read only the selected Engine projection and its published metadata."""
    bindings = {item.reference: item for item in config.bindings} if config else {}
    if manifest_filename not in {"task.json", "workspace.json"}:
        raise DatasetMountError("Unsupported environment projection")

    def require_selected_bindings(selected: set[str]) -> None:
        unused = set(bindings) - selected
        if unused:
            raise DatasetMountError(
                "Dataset bindings are not selected by this Task: "
                + ", ".join(sorted(unused))
            )

    if not task_package:
        require_selected_bindings(set())
        return None
    package_path = PurePosixPath(task_package)
    try:
        relative = package_path.relative_to("/task")
    except ValueError as error:
        raise DatasetMountError(
            "LIFEWORLD_TASK_PACKAGE must identify a directory below /task"
        ) from error
    if not relative.parts or ".." in relative.parts:
        raise DatasetMountError("Invalid Engine task package directory")
    environment_dir = environment_dir.resolve()
    task_file = (environment_dir / str(relative) / manifest_filename).resolve()
    if not task_file.is_relative_to(environment_dir):
        raise DatasetMountError(
            "Engine task projection leaves the environment directory"
        )
    projection = _read_json(task_file.read_bytes(), "Engine task projection")
    if not isinstance(projection, dict):
        raise DatasetMountError("Engine task projection must be an object")
    plan = projection.get("data_plan")
    if plan is None:
        # Harbor does not own Task schema validation; tasks with no selected
        # datasets need no shared dataset mount. Engine validates the projection.
        require_selected_bindings(set())
        return None
    if not isinstance(plan, dict) or not isinstance(plan.get("datasets"), list):
        raise DatasetMountError("Engine data_plan requires a dataset lock list")
    locks = plan["datasets"]
    identities = set()
    for lock in locks:
        dataset_id, _revision = _validate_lock(lock)
        if dataset_id in identities:
            raise DatasetMountError(
                f"World selects a dataset more than once: {dataset_id}"
            )
        identities.add(dataset_id)
    require_selected_bindings({lock["ref"] for lock in locks})
    if not locks:
        return None
    if config is None:
        raise DatasetMountError(
            "Selected datasets require environment.kwargs.engine_dataset_root "
            "or engine_dataset_bindings"
        )
    unbound = [lock["ref"] for lock in locks if lock["ref"] not in bindings]
    volumes = []
    if unbound:
        if config.controller_root is None or config.host_path is None:
            raise DatasetMountError(
                "Unbound selected datasets require engine_dataset_root: "
                + ", ".join(unbound)
            )
        if not config.controller_root.is_dir():
            raise DatasetMountError(
                f"Published dataset directory does not exist: {config.controller_root}"
            )
        volumes.append(
            DatasetMountVolume("datasets", config.host_path, DATASET_MOUNT_PATH)
        )
    mounted_bindings = {}
    for index, binding in enumerate(config.bindings):
        mount_path = f"{DATASET_BINDINGS_MOUNT_PATH}/{index}"
        mounted_bindings[binding.reference] = mount_path
        volumes.append(
            DatasetMountVolume(
                f"dataset-binding-{index}", binding.host_path, mount_path
            )
        )
    for lock in locks:
        binding = bindings.get(lock["ref"])
        if binding is not None:
            directory = binding.controller_path
        else:
            assert config.controller_root is not None
            dataset_id, revision = _validate_lock(lock)
            directory = (config.controller_root / dataset_id / revision).resolve()
            if not directory.is_relative_to(config.controller_root):
                raise DatasetMountError(
                    f"Dataset directory leaves the configured root: {lock['ref']}"
                )
        _validate_metadata(directory, lock)
    return PreparedDatasetMount(
        config,
        str(package_path / manifest_filename),
        len(locks),
        tuple(volumes),
        mounted_bindings,
    )
