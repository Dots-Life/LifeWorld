"""Streaming JSONL publication into immutable, digest-locked SQLite datasets."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any

from lifeworld.core.events import ENGINE_VERSION
from .schema import (
    DatasetError,
    NAME,
    exact,
    parse_reference,
    pointer,
    sqlite_expression,
    validate_digest,
    validate_manifest,
    validate_record,
    validate_table,
)


def canonical(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key {key!r}")
        value[key] = item
    return value


def _json(text, path):
    def bad_constant(value):
        raise ValueError(f"non-finite JSON value {value}")

    try:
        return json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=bad_constant
        )
    except (ValueError, TypeError) as exc:
        raise DatasetError("invalid_json", str(path), str(exc)) from exc


def _owned(root, value):
    if type(value) is not str or not value or Path(value).is_absolute():
        raise DatasetError("invalid_path", str(root), str(value))
    candidate = (root / value).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise DatasetError("missing_file", str(root), value)
    return candidate


def dataset_root(root=None):
    configured = root or os.environ.get("LIFEWORLD_DATASET_ROOT")
    return (
        Path(configured).resolve()
        if configured
        else Path(__file__).resolve().parents[2] / "packages" / "dataset" / "releases"
    )


def dataset_bindings() -> dict[str, Path]:
    """Read exact deployment bindings without changing the default dataset root."""
    setting = "LIFEWORLD_DATASET_BINDINGS"
    configured = os.environ.get(setting)
    if configured is None:
        return {}
    value = _json(configured, setting)
    if type(value) is not dict:
        raise DatasetError(
            "invalid_bindings", setting, "expected ref to absolute directory mapping"
        )
    bindings = {}
    for ref, location in value.items():
        parse_reference(ref)
        path = Path(location) if type(location) is str else None
        if (
            path is None
            or not path.is_absolute()
            or ".." in path.parts
            or "\x00" in location
        ):
            raise DatasetError(
                "invalid_binding_path",
                setting + "/" + ref,
                "expected an absolute artifact directory",
            )
        try:
            resolved = path.resolve()
            if not resolved.is_dir():
                raise DatasetError(
                    "artifact_unavailable",
                    str(path),
                    "bound artifact directory does not exist",
                )
        except OSError as exc:
            raise DatasetError("artifact_unavailable", str(path), str(exc)) from exc
        bindings[ref] = resolved
    return bindings


@dataclass(frozen=True)
class LoadedDataset:
    root: Path
    manifest: dict[str, Any]
    artifact_digest: str

    @property
    def ref(self):
        return self.manifest["ref"]

    @property
    def dataset_id(self):
        return self.manifest["dataset_id"]

    @property
    def revision(self):
        return self.manifest["revision"]

    @property
    def source_digest(self):
        return self.manifest["source_digest"]

    @property
    def tables(self):
        return self.manifest["tables"]

    def lock(self):
        return {
            "ref": self.ref,
            "artifact_digest": self.artifact_digest,
            "source_digest": self.source_digest,
        }

    def connect(self):
        connection = sqlite3.connect(
            (self.root / self.manifest["database"]["path"]).as_uri()
            + "?mode=ro&immutable=1",
            uri=True,
        )
        connection.execute("PRAGMA query_only=ON")
        return connection


def load_artifact(path, expected_digest=None):
    root = Path(path).resolve()
    if root.name == "artifact.json" and root.is_file():
        root = root.parent
    manifest_path = root / "artifact.json"
    try:
        digest = file_digest(manifest_path)
        manifest = _json(manifest_path.read_text(encoding="utf-8"), manifest_path)
    except OSError as exc:
        raise DatasetError("artifact_unavailable", str(root), str(exc)) from exc
    if expected_digest is not None:
        validate_digest(expected_digest, "artifact_digest")
        if digest != expected_digest:
            raise DatasetError(
                "artifact_digest_mismatch",
                str(root),
                "artifact manifest differs from its lock",
            )
    exact(
        manifest,
        {
            "schema_id",
            "engine_version",
            "ref",
            "dataset_id",
            "revision",
            "source_digest",
            "database",
            "tables",
            "assets",
            "dependencies",
        },
        path="artifact",
        required={
            "schema_id",
            "engine_version",
            "ref",
            "dataset_id",
            "revision",
            "source_digest",
            "database",
            "tables",
            "assets",
            "dependencies",
        },
    )
    if (
        manifest["schema_id"] != "lifeworld.dataset-artifact"
        or manifest["engine_version"] != ENGINE_VERSION
    ):
        raise DatasetError(
            "incompatible_artifact", str(root), "unsupported dataset artifact"
        )
    if parse_reference(manifest["ref"]) != (
        manifest["dataset_id"],
        manifest["revision"],
    ):
        raise DatasetError("identity_mismatch", str(root), manifest["ref"])
    validate_digest(manifest["source_digest"], "source_digest")
    if type(manifest["tables"]) is not dict or not manifest["tables"]:
        raise DatasetError("invalid_tables", str(root), "artifact requires tables")
    # Apply the identical source contract to published table declarations;
    # storage metadata adds no alternate permissive schema language.
    source_contract = {
        key: deepcopy(manifest[key])
        for key in (
            "engine_version",
            "dataset_id",
            "revision",
            "assets",
            "dependencies",
        )
    }
    source_contract["schema_id"] = "lifeworld.dataset"
    source_contract["tables"] = {}
    for name, definition in manifest["tables"].items():
        if type(definition) is not dict:
            raise DatasetError("invalid_table", "tables/" + name, "expected an object")
        source_contract["tables"][name] = {
            key: deepcopy(value)
            for key, value in definition.items()
            if key not in {"sqlite_table", "key_column", "data_column", "row_count"}
        }
        source_contract["tables"][name]["source"] = "published.jsonl"
    validate_manifest(source_contract)
    for name, table in manifest["tables"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise DatasetError("invalid_table_name", "tables", str(name))
        validate_table(table, path="tables/" + name, source=False)
        if (
            table.get("sqlite_table")
            != "table_" + str(sorted(manifest["tables"]).index(name))
            or table.get("key_column") != "key"
            or table.get("data_column") != "data"
            or type(table.get("row_count")) is not int
            or table["row_count"] < 0
        ):
            raise DatasetError(
                "invalid_table_storage", "tables/" + name, "invalid SQLite mapping"
            )
    database = manifest["database"]
    exact(database, {"path", "sha256"}, path="database", required={"path", "sha256"})
    if database["path"] != "data.sqlite":
        raise DatasetError("invalid_database_path", "database", str(database["path"]))
    validate_digest(database["sha256"], "database")
    if file_digest(_owned(root, database["path"])) != database["sha256"]:
        raise DatasetError(
            "database_digest_mismatch", str(root), "SQLite bytes differ from artifact"
        )
    for name, asset in manifest["assets"].items():
        exact(
            asset,
            {"path", "sha256", "media_type"},
            path="assets/" + name,
            required={"path", "sha256", "media_type"},
        )
        validate_digest(asset["sha256"], "assets/" + name)
        if file_digest(_owned(root, asset["path"])) != asset["sha256"]:
            raise DatasetError(
                "asset_digest_mismatch", "assets/" + name, "asset differs from artifact"
            )
    return LoadedDataset(root, manifest, digest)


def resolve_dataset(ref, root=None, expected_digest=None):
    dataset_id, revision = parse_reference(ref)
    if expected_digest is not None:
        validate_digest(expected_digest, "artifact_digest")
    bindings = dataset_bindings() if root is None else {}
    location = bindings.get(ref, dataset_root(root) / dataset_id / revision)
    artifact = load_artifact(location, expected_digest=expected_digest)
    if artifact.ref != ref:
        raise DatasetError("identity_mismatch", ref, artifact.ref)
    return artifact


def _source(source):
    root = Path(source).resolve()
    if root.name == "dataset.json" and root.is_file():
        root = root.parent
    path = root / "dataset.json"
    try:
        value = validate_manifest(_json(path.read_text(encoding="utf-8"), path))
    except OSError as exc:
        raise DatasetError("source_unavailable", str(root), str(exc)) from exc
    files = {"dataset.json": file_digest(path)}
    for table in value["tables"].values():
        file = _owned(root, table["source"])
        files[table["source"]] = file_digest(file)
    for name, asset in value.get("assets", {}).items():
        digest = file_digest(_owned(root, asset["path"]))
        if digest != asset["sha256"]:
            raise DatasetError(
                "asset_digest_mismatch",
                "assets/" + name,
                "source asset differs from declared digest",
            )
        files[asset["path"]] = digest
    digest = hashlib.sha256(canonical(files).encode()).hexdigest()
    return root, value, digest


def _target_schema(source_table, fk, tables, dependencies):
    if "dataset_ref" in fk:
        dependency = dependencies.get(fk["dataset_ref"])
        if dependency is None:
            raise DatasetError(
                "undeclared_dependency", "foreign_keys", fk["dataset_ref"]
            )
        targets = dependency.tables
    else:
        targets = tables
    target = targets.get(fk["table"])
    if target is None:
        raise DatasetError("unknown_foreign_table", "foreign_keys", fk["table"])
    fields = fk["target_fields"]
    if fields != [target["primary_key"]] and fields not in target.get("unique", []):
        raise DatasetError("nonunique_foreign_target", "foreign_keys", str(fields))
    for left, right in zip(fk["fields"], fields):
        a = set(
            source_table["schema"]["properties"][left]["type"]
            if isinstance(source_table["schema"]["properties"][left]["type"], list)
            else [source_table["schema"]["properties"][left]["type"]]
        ) - {"null"}
        definition = target["schema"]["properties"].get(right)
        if definition is None:
            raise DatasetError("unknown_foreign_field", "foreign_keys", right)
        b = set(
            definition["type"]
            if isinstance(definition["type"], list)
            else [definition["type"]]
        ) - {"null"}
        if a != b:
            raise DatasetError(
                "foreign_type_mismatch", "foreign_keys", f"{left} -> {right}"
            )
    return target


def _build(source_root, source, digest, target, dependencies):
    tables = {}
    for index, (name, table) in enumerate(sorted(source["tables"].items())):
        tables[name] = {
            key: deepcopy(value) for key, value in table.items() if key != "source"
        }
        tables[name].update(
            sqlite_table=f"table_{index}",
            key_column="key",
            data_column="data",
            row_count=0,
        )
    connection = sqlite3.connect(target / "data.sqlite")
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        for index, (name, table) in enumerate(tables.items()):
            sql_table = table["sqlite_table"]
            connection.execute(
                f"CREATE TABLE {sql_table} (key TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL) WITHOUT ROWID"
            )
            for position, fields in enumerate(table.get("unique", [])):
                expressions = ", ".join(sqlite_expression(field) for field in fields)
                connection.execute(
                    f"CREATE UNIQUE INDEX unique_{index}_{position} ON {sql_table} ({expressions})"
                )
            index_fields = list(table.get("indexes", []))
            automatic = [table.get("partition_by", [])] + [
                fk["fields"] for fk in table.get("foreign_keys", [])
            ]
            for fields in automatic:
                if fields and fields not in index_fields:
                    index_fields.append(fields)
            for position, fields in enumerate(index_fields):
                expressions = ", ".join(
                    [*(sqlite_expression(field) for field in fields), "key"]
                )
                connection.execute(
                    f"CREATE INDEX index_{index}_{position} ON {sql_table} ({expressions})"
                )
            file = _owned(source_root, source["tables"][name]["source"])
            with file.open(encoding="utf-8") as stream:
                for line_number, line in enumerate(stream, 1):
                    location = f"{name}:{line_number}"
                    if not line.strip():
                        raise DatasetError(
                            "empty_jsonl_row",
                            location,
                            "each line must contain one record",
                        )
                    row = _json(line, location)
                    validate_record(row, table, path=location)
                    for reference in table.get("asset_refs", []):
                        value = pointer(row, reference["path"], label=location)
                        for asset in (
                            [value]
                            if reference["cardinality"] == "one"
                            else (value or [])
                        ):
                            if asset is not None and asset not in source.get(
                                "assets", {}
                            ):
                                raise DatasetError("missing_asset", location, asset)
                    try:
                        connection.execute(
                            f"INSERT INTO {sql_table} (key,data) VALUES (?,?)",
                            (row[table["primary_key"]], canonical(row)),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise DatasetError(
                            "duplicate_key_or_unique", location, str(exc)
                        ) from exc
                    table["row_count"] += 1
        # All local rows exist before cross-table checks, so forward FK references
        # and cycles are legal while dangling references fail publication.
        # Finish writes to the unpublished temporary database before attaching
        # one dependency at a time. This avoids SQLite's fixed ATTACH limit.
        connection.commit()
        for name, table in tables.items():
            for fk in table.get("foreign_keys", []):
                other = _target_schema(table, fk, tables, dependencies)
                sql_target = other["sqlite_table"]
                if "dataset_ref" in fk:
                    dependency = dependencies[fk["dataset_ref"]]
                    database = dependency.root / dependency.manifest["database"]["path"]
                    connection.execute(
                        "ATTACH DATABASE ? AS dependency", (str(database),)
                    )
                    sql_target = "dependency." + sql_target
                source_fields = [
                    sqlite_expression(field).replace("(data,", "(s.data,")
                    for field in fk["fields"]
                ]
                target_fields = [
                    "t.key"
                    if field == other["primary_key"]
                    else sqlite_expression(field).replace("(data,", "(t.data,")
                    for field in fk["target_fields"]
                ]
                present = " AND ".join(
                    f"{field} IS NOT NULL" for field in source_fields
                )
                match = " AND ".join(
                    f"{left}={right}"
                    for left, right in zip(source_fields, target_fields)
                )
                try:
                    bad = connection.execute(
                        f"SELECT s.key FROM {table['sqlite_table']} s WHERE {present} AND NOT EXISTS (SELECT 1 FROM {sql_target} t WHERE {match}) LIMIT 1"
                    ).fetchone()
                finally:
                    if "dataset_ref" in fk:
                        connection.execute("DETACH DATABASE dependency")
                if bad is not None:
                    raise DatasetError(
                        "foreign_key_violation", f"{name}/{bad[0]}", str(fk)
                    )
        connection.commit()
    finally:
        connection.close()
    assets = {}
    for asset_id, asset in sorted(source.get("assets", {}).items()):
        relative = "assets/" + asset["sha256"] + "-" + Path(asset["path"]).name
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(_owned(source_root, asset["path"]), destination)
        assets[asset_id] = {**asset, "path": relative}
    manifest = {
        "schema_id": "lifeworld.dataset-artifact",
        "engine_version": ENGINE_VERSION,
        "ref": f"dataset://{source['dataset_id']}@{source['revision']}",
        "dataset_id": source["dataset_id"],
        "revision": source["revision"],
        "source_digest": digest,
        "database": {
            "path": "data.sqlite",
            "sha256": file_digest(target / "data.sqlite"),
        },
        "tables": tables,
        "assets": assets,
        "dependencies": source.get("dependencies", []),
    }
    (target / "artifact.json").write_text(canonical(manifest) + "\n", encoding="utf-8")


def _reader_gid():
    value = os.environ.get("LIFEWORLD_DATASET_READER_GID", "").strip()
    if not value:
        return None
    try:
        gid = int(value)
        if not 0 <= gid < 2**32 - 1:
            raise ValueError("group ID is outside the supported range")
    except ValueError as exc:
        raise DatasetError(
            "invalid_reader_gid",
            "LIFEWORLD_DATASET_READER_GID",
            "expected a nonnegative numeric group ID",
        ) from exc
    return gid


def _publication_permissions(path, *, directory, reader_gid):
    try:
        if reader_gid is not None and path.stat().st_gid != reader_gid:
            os.chown(path, -1, reader_gid)
        path.chmod(0o750 if directory else 0o640)
    except OSError as exc:
        raise DatasetError(
            "dataset_permission_denied",
            str(path),
            f"Cannot set publication mode/group for reader GID {reader_gid!r}: {exc}. "
            "Use a publisher authorized for that group, or omit "
            "LIFEWORLD_DATASET_READER_GID for local publication.",
        ) from exc


def _normalize_release_permissions(root, reader_gid):
    """Grant only the owner and selected Engine group access to a release."""
    _publication_permissions(root, directory=True, reader_gid=reader_gid)
    for path in root.rglob("*"):
        if path.is_symlink():
            raise DatasetError(
                "invalid_artifact_file",
                str(path),
                "published releases cannot contain symlinks",
            )
        if not path.is_dir() and not path.is_file():
            raise DatasetError(
                "invalid_artifact_file",
                str(path),
                "expected a directory or regular file",
            )
        _publication_permissions(path, directory=path.is_dir(), reader_gid=reader_gid)


def _publication_dependencies(manifest, root, dependency_artifacts):
    if dependency_artifacts is not None and not isinstance(
        dependency_artifacts, Mapping
    ):
        raise DatasetError(
            "invalid_dependencies",
            "dependency_artifacts",
            "expected ref to LoadedDataset mapping",
        )
    supplied = dependency_artifacts or {}
    for ref, artifact in supplied.items():
        parse_reference(ref)
        if not isinstance(artifact, LoadedDataset):
            raise DatasetError(
                "invalid_dependency_artifact", ref, "expected LoadedDataset"
            )
        if artifact.ref != ref:
            raise DatasetError("identity_mismatch", ref, artifact.ref)
        validate_digest(artifact.artifact_digest, ref + "/artifact_digest")
    dependencies = {}
    for item in manifest.get("dependencies", []):
        ref, expected = item["ref"], item["artifact_digest"]
        if ref in supplied:
            candidate = supplied[ref]
            if candidate.artifact_digest != expected:
                raise DatasetError(
                    "artifact_digest_mismatch",
                    ref,
                    "dependency differs from the source manifest lock",
                )
            artifact = load_artifact(candidate.root, expected_digest=expected)
            if artifact.ref != ref:
                raise DatasetError("identity_mismatch", ref, artifact.ref)
            if artifact.lock() != candidate.lock():
                raise DatasetError(
                    "dependency_lock_mismatch",
                    ref,
                    "loaded dependency differs from its actual artifact",
                )
        else:
            artifact = resolve_dataset(ref, root, expected_digest=expected)
        dependencies[ref] = artifact
    return dependencies


def publish_dataset(
    source,
    output_root=None,
    *,
    dependency_artifacts: Mapping[str, LoadedDataset] | None = None,
):
    source_root, manifest, digest = _source(source)
    reader_gid = _reader_gid()
    root = dataset_root(output_root)
    root.mkdir(parents=True, exist_ok=True)
    # A previously local publication may later be used by a non-root Engine.
    # Readers need traversal permission on the shared root and namespace too.
    _publication_permissions(root, directory=True, reader_gid=reader_gid)
    target = root / manifest["dataset_id"] / manifest["revision"]
    target.parent.mkdir(parents=True, exist_ok=True)
    _publication_permissions(target.parent, directory=True, reader_gid=reader_gid)
    # One immutable revision has a single writer across CLI/compiler processes.
    with (root / ".publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dependencies = (
            _publication_dependencies(manifest, root, dependency_artifacts)
            if dependency_artifacts is not None
            else None
        )
        if target.exists():
            artifact = load_artifact(target)
            if artifact.source_digest != digest:
                raise DatasetError(
                    "revision_conflict",
                    artifact.ref,
                    "source changed; publish a new dataset revision",
                )
            _normalize_release_permissions(target, reader_gid)
            return artifact
        if dependencies is None:
            dependencies = _publication_dependencies(manifest, root, None)
        temporary = Path(tempfile.mkdtemp(prefix=".publish-", dir=target.parent))
        try:
            _build(source_root, manifest, digest, temporary, dependencies)
            # A source edited while being indexed cannot acquire an old digest.
            if _source(source_root)[2] != digest:
                raise DatasetError(
                    "source_changed",
                    str(source_root),
                    "source changed during publication",
                )
            load_artifact(temporary)
            _normalize_release_permissions(temporary, reader_gid)
            temporary.rename(target)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return load_artifact(target)


def snapshot_artifact(artifact: LoadedDataset, output_root: Path) -> LoadedDataset:
    """Preserve the exact published bytes; never rebuild a locked SQLite release."""
    reader_gid = _reader_gid()
    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    _publication_permissions(root, directory=True, reader_gid=reader_gid)
    target = root / artifact.artifact_digest
    with (root / ".snapshot.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.exists():
            temporary = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=root))
            try:
                files = ["artifact.json", artifact.manifest["database"]["path"]]
                files.extend(
                    asset["path"] for asset in artifact.manifest["assets"].values()
                )
                for relative in files:
                    source = _owned(artifact.root, relative)
                    destination = temporary / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                copied = load_artifact(
                    temporary, expected_digest=artifact.artifact_digest
                )
                if copied.lock() != artifact.lock():
                    raise DatasetError(
                        "snapshot_identity_mismatch",
                        artifact.ref,
                        "copied dataset differs from its lock",
                    )
                _normalize_release_permissions(temporary, reader_gid)
                temporary.rename(target)
            finally:
                if temporary.exists():
                    shutil.rmtree(temporary)
        frozen = load_artifact(target, expected_digest=artifact.artifact_digest)
        if frozen.lock() != artifact.lock():
            raise DatasetError(
                "snapshot_identity_mismatch",
                artifact.ref,
                "saved dataset differs from its lock",
            )
        return frozen
