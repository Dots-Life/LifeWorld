"""Atomic, versioned model registry independent of a platform code release.

Definitions retain environment references. Only a gateway worker materializes
private credentials for a new deployment; snapshots and provenance are secret-free.

Aliases are never removed. An alias may be redefined only through a new
version (``replace_registry``); each version keeps who changed it, when and
which fields -- never credential values. Model rows stay pure LiteLLM
definitions so their digests remain stable; version metadata lives beside them
in the optional ``versions`` map (records without it are version 1).
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading

from .configuration import ENDPOINT_PROTOCOLS, model_digest, validate_models

SCHEMA = "lifeworld.model-registry"
SNAPSHOT = "current.json"
MAX_BYTES = 16 * 1024 * 1024
_observed = {}
_observation_lock = threading.RLock()


def _read_private(path: Path, *, limit=MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
            or info.st_size > limit
        ):
            raise ValueError(
                "model registry input must be a bounded private regular file"
            )
        return source.read(limit + 1)


_BASE_KEYS = {"schema_id", "revision", "models", "availability"}
_HISTORY_KEYS = {"version", "digest", "actor", "at", "changed_fields"}


def _validate_versions(versions, names):
    if not isinstance(versions, dict) or not set(versions) <= names:
        raise ValueError("invalid model registry versions")
    for meta in versions.values():
        if (
            not isinstance(meta, dict)
            or set(meta) != {"version", "registered_by", "updated_by", "history"}
            or type(meta["version"]) is not int
            or meta["version"] < 1
            or not all(
                value is None or isinstance(value, str)
                for value in (meta["registered_by"], meta["updated_by"])
            )
            or not isinstance(meta["history"], list)
        ):
            raise ValueError("invalid model registry version record")
        previous = 0
        for entry in meta["history"]:
            if (
                not isinstance(entry, dict)
                or set(entry) != _HISTORY_KEYS
                or type(entry["version"]) is not int
                or entry["version"] <= previous
                or not isinstance(entry["digest"], str)
                or not isinstance(entry["changed_fields"], list)
                or not all(isinstance(f, str) for f in entry["changed_fields"])
            ):
                raise ValueError("invalid model registry version history")
            previous = entry["version"]
        if meta["history"] and meta["history"][-1]["version"] != meta["version"]:
            raise ValueError("model registry history does not end at the current version")


def model_version(document: dict, name: str) -> int:
    meta = (document.get("versions") or {}).get(name)
    return meta["version"] if meta else 1


def version_record(document: dict, name: str) -> dict:
    """Public version metadata; legacy records are version 1 without history."""
    meta = (document.get("versions") or {}).get(name)
    if meta:
        return deepcopy(meta)
    return {"version": 1, "registered_by": None, "updated_by": None, "history": []}


def _validate(document):
    if not isinstance(document, dict) or set(document) not in (
        _BASE_KEYS,
        _BASE_KEYS | {"versions"},
    ):
        raise ValueError("invalid model registry snapshot")
    if (
        document["schema_id"] != SCHEMA
        or type(document["revision"]) is not int
        or document["revision"] < 1
    ):
        raise ValueError("invalid model registry revision")
    models = validate_models(document["models"])
    names = {row["model_name"] for row in models}
    availability = document["availability"]
    if not isinstance(availability, dict) or set(availability) != names:
        raise ValueError("registry must retain exact per-model capability receipts")
    for model in models:
        receipt = availability[model["model_name"]]
        supported = {
            ENDPOINT_PROTOCOLS[path]
            for path in model["model_info"]["supported_endpoints"]
        }
        if (
            not isinstance(receipt, dict)
            or receipt.get("digest") != model_digest(model)
            or not isinstance(receipt.get("protocols"), list)
            or not receipt["protocols"]
            or len(set(receipt["protocols"])) != len(receipt["protocols"])
            or not set(receipt["protocols"]) <= supported
            or receipt.get("unavailable_reason") is not None
            or type(receipt.get("native_pdf")) is not bool
        ):
            raise ValueError(
                "model registry capability receipt is absent or mismatched"
            )
    if "versions" in document:
        _validate_versions(document["versions"], names)
    return document


def read_registry(root: Path) -> dict:
    root = Path(root)
    if root.is_symlink():
        raise ValueError("model registry root must not be a symlink")
    return _validate(json.loads(_read_private(root / SNAPSHOT)))


def _publish(root, document):
    _validate(document)
    fd, temporary = tempfile.mkstemp(prefix=".registry-", dir=root)
    try:
        with os.fdopen(fd, "w") as target:
            json.dump(document, target, ensure_ascii=False)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, root / SNAPSHOT)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _locked(root):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("model registry root must not be a symlink")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(root / ".registry.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as owner:
        if not stat.S_ISREG(os.fstat(owner.fileno()).st_mode):
            raise ValueError("invalid model registry owner")
        fcntl.flock(owner, fcntl.LOCK_EX)
        yield root


def require_monotonic(previous, current):
    """Aliases are never removed; a redefinition needs a newer version."""
    old = {row["model_name"]: row for row in previous["models"]}
    new = {row["model_name"]: row for row in current["models"]}
    if current["revision"] < previous["revision"]:
        raise ValueError("model registry revision moved backwards")
    for name, row in old.items():
        if name not in new:
            raise ValueError("model registry cannot change or remove an existing alias")
        before, after = model_version(previous, name), model_version(current, name)
        if after < before:
            raise ValueError("model registry version moved backwards")
        same = new[name] == row and current["availability"].get(name) == previous[
            "availability"
        ].get(name)
        if not same and after == before:
            raise ValueError(
                "model registry cannot change or remove an existing alias without a new version"
            )
    if current["revision"] == previous["revision"] and current != previous:
        raise ValueError("model registry changed without a new revision")


# Retained name for existing callers; replacement now requires a new version.
require_add_only = require_monotonic


def _now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def initialize_registry(root: Path, models: list, availability: dict) -> dict:
    document = _validate(
        {
            "schema_id": SCHEMA,
            "revision": 1,
            "models": deepcopy(models),
            "availability": deepcopy(availability),
        }
    )
    with _locked(root) as root:
        if (root / SNAPSHOT).exists():
            current = read_registry(root)
            require_monotonic(document, current)
            return current
        _publish(root, document)
        return document


def append_registry(
    root: Path,
    model: dict,
    availability: dict,
    *,
    expected_revision: int | None = None,
    actor: str | None = None,
) -> dict:
    with _locked(root) as root:
        previous = read_registry(root)
        name = model.get("model_name")
        existing = next(
            (row for row in previous["models"] if row["model_name"] == name), None
        )
        if existing is not None:
            if existing == model and previous["availability"][name] == availability:
                return previous
            raise ValueError("model alias is immutable; use a new alias")
        if expected_revision is not None and expected_revision != previous["revision"]:
            raise ValueError("model registry publication revision changed")
        current = {
            "schema_id": SCHEMA,
            "revision": previous["revision"] + 1,
            "models": [*previous["models"], deepcopy(model)],
            "availability": {**previous["availability"], name: deepcopy(availability)},
            "versions": {
                **deepcopy(previous.get("versions") or {}),
                name: {
                    "version": 1,
                    "registered_by": actor,
                    "updated_by": actor,
                    "history": [
                        {
                            "version": 1,
                            "digest": model_digest(model),
                            "actor": actor,
                            "at": _now(),
                            "changed_fields": ["created"],
                        }
                    ],
                },
            },
        }
        _validate(current)
        require_monotonic(previous, current)
        _publish(root, current)
        return current


def replace_registry(
    root: Path,
    model: dict,
    availability: dict,
    *,
    expected_version: int,
    actor: str | None,
    changed_fields: list[str],
    expected_revision: int | None = None,
) -> dict:
    """Publish a new version of an existing alias (compare-and-set)."""
    with _locked(root) as root:
        previous = read_registry(root)
        name = model.get("model_name")
        index = next(
            (i for i, row in enumerate(previous["models"]) if row["model_name"] == name),
            None,
        )
        if index is None:
            raise ValueError("model alias is not registered")
        version = model_version(previous, name)
        if type(expected_version) is not int or expected_version != version:
            raise ValueError(
                f"model version changed (current v{version}); reload and edit again"
            )
        if expected_revision is not None and expected_revision != previous["revision"]:
            raise ValueError("model registry publication revision changed")
        if (
            previous["models"][index] == model
            and previous["availability"][name] == availability
            and not changed_fields
        ):
            return previous
        meta = version_record(previous, name)
        if not meta["history"]:
            # Legacy record: keep its original definition as version 1.
            meta["history"].append(
                {
                    "version": 1,
                    "digest": model_digest(previous["models"][index]),
                    "actor": meta["registered_by"],
                    "at": None,
                    "changed_fields": ["created"],
                }
            )
        meta["version"] = version + 1
        meta["updated_by"] = actor
        meta["history"].append(
            {
                "version": version + 1,
                "digest": model_digest(model),
                "actor": actor,
                "at": _now(),
                "changed_fields": sorted(set(changed_fields)),
            }
        )
        models = deepcopy(previous["models"])
        models[index] = deepcopy(model)
        current = {
            "schema_id": SCHEMA,
            "revision": previous["revision"] + 1,
            "models": models,
            "availability": {**previous["availability"], name: deepcopy(availability)},
            "versions": {**deepcopy(previous.get("versions") or {}), name: meta},
        }
        _validate(current)
        require_monotonic(previous, current)
        _publish(root, current)
        return current


def bind_registry(state: Path, registry_root: Path) -> None:
    """Bind only a newly prepared gateway; historical evidence keeps its source."""
    state, root = Path(state), Path(registry_root).resolve(strict=True)
    current = read_registry(root)
    baseline = json.loads((state / "models.json").read_text())
    indexed = {row["model_name"]: row for row in current["models"]}
    if any(indexed.get(row["model_name"]) != row for row in baseline):
        raise ValueError("gateway startup models differ from registry")
    value = {"schema_id": "lifeworld.model-registry-binding", "root": str(root)}
    path = state / "registry-binding.json"
    if path.exists() or path.is_symlink():
        if json.loads(_read_private(path)) != value:
            raise ValueError("gateway registry binding is immutable")
        return
    from .dump import write_json

    write_json(path, value)


def bound_registry(state: Path) -> Path | None:
    path = Path(state) / "registry-binding.json"
    if not path.exists() and not path.is_symlink():
        return None
    value = json.loads(_read_private(path))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_id", "root"}
        or value["schema_id"] != "lifeworld.model-registry-binding"
        or not isinstance(value["root"], str)
        or not Path(value["root"]).is_absolute()
    ):
        raise ValueError("invalid gateway registry binding")
    return Path(value["root"])


def registered_snapshot(state: Path) -> dict:
    state = Path(state)
    models = json.loads((state / "models.json").read_text())
    path = state / "availability.json"
    baseline = json.loads(path.read_text()) if path.exists() else {}
    configured = bound_registry(state)
    if not configured:
        return {"revision": 0, "models": models, "availability": baseline}
    with _observation_lock:
        current = read_registry(configured)
        indexed = {row["model_name"]: row for row in current["models"]}
        for row in models:
            name = row["model_name"]
            # A startup alias may differ only through a published new version.
            if name not in indexed or (
                indexed[name] != row and model_version(current, name) < 2
            ):
                raise ValueError(
                    "model registry conflicts with the gateway startup definition"
                )
        key = str(state.resolve())
        if key in _observed:
            require_monotonic(_observed[key], current)
        _observed[key] = current
        return deepcopy(current)


def registered_models(state: Path) -> list:
    return registered_snapshot(state)["models"]


def registered_availability(state: Path) -> dict:
    return registered_snapshot(state)["availability"]


def public_models(snapshot: dict) -> list:
    return [
        {
            "id": row["model_name"],
            "label": row["model_name"],
            "protocols": list(snapshot["availability"][row["model_name"]]["protocols"]),
            "unavailable_reason": snapshot["availability"][row["model_name"]].get(
                "unavailable_reason"
            ),
        }
        for row in snapshot["models"]
    ]


def registry_public_models(root: Path) -> list:
    return public_models(read_registry(root))


def registry_provenance(state: Path) -> dict:
    original = json.loads((Path(state) / "provenance.json").read_text())
    if bound_registry(state) is None:
        return original
    snapshot = registered_snapshot(state)
    public = [
        {
            "model_name": row["model_name"],
            "provider_model": row["litellm_params"]["model"],
            "digest": model_digest(row),
        }
        for row in snapshot["models"]
    ]
    digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        **original,
        "models": public,
        "model_registry": {
            "schema_id": SCHEMA,
            "revision": snapshot["revision"],
            "sha256": digest,
            "models": public,
        },
    }


def resolved_model(row: dict, *, credential_path: Path | None = None) -> dict:
    """Materialize only referenced secrets in a new private Router deployment."""
    from dotenv import dotenv_values

    validate_models([row])
    path = (
        credential_path
        if credential_path is not None
        else Path(os.environ["LIFEWORLD_MODEL_CREDENTIAL_ENV"])
    )
    values = dotenv_values(
        stream=io.StringIO(_read_private(path, limit=1024 * 1024).decode()),
        interpolate=False,
    )
    # Self-service user keys live in their own private file and only fill
    # LIFEWORLD_USER_MODEL_* names; operator secrets always take precedence.
    user_path = os.environ.get("LIFEWORLD_USER_MODEL_CREDENTIAL_ENV")
    if credential_path is None and user_path and Path(user_path).is_file():
        user_values = dotenv_values(
            stream=io.StringIO(_read_private(Path(user_path), limit=1024 * 1024).decode()),
            interpolate=False,
        )
        for key, value in user_values.items():
            if key.startswith("LIFEWORLD_USER_MODEL_") and key not in values:
                values[key] = value

    def resolve(value):
        if isinstance(value, str) and value.startswith("os.environ/"):
            key = value[len("os.environ/") :]
            secret = values.get(key)
            if not isinstance(secret, str) or not secret:
                raise ValueError("new model credential reference is not available")
            return secret
        if isinstance(value, dict):
            return {key: resolve(child) for key, child in value.items()}
        if isinstance(value, list):
            return [resolve(child) for child in value]
        return value

    return resolve(deepcopy(row))
