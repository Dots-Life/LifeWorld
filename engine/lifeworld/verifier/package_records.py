"""Independent development evidence over committed package records.

This trusted reader does not call a package's query handlers. Its output belongs
in the development control plane, never in an agent's application response.
Formal benchmark scoring continues to use its compiled typed truth contract.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json

from lifeworld.authoring.schema import validate_value


class PackageEvidenceError(ValueError):
    pass


def _digest(value):
    data = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


def package_record_catalog(world):
    with world.kernel._write_lock:
        world.kernel.ensure_healthy()
        if not world.ctx.has_system("plugins"):
            return []
        return [
            {
                "instance_id": runtime.instance_id,
                "package_id": runtime.package_id,
                "record_type": record_type,
                "schema": deepcopy(schema),
                "schema_digest": _digest(schema),
            }
            for _, runtime in sorted(world.get_system("plugins").instances.items())
            for record_type, schema in sorted(runtime.record_schemas.items())
        ]


def project_package_records(
    world, *, instance_id, record_type, where=None, offset=0, limit=100
):
    """Read schema-checked committed records at one evidence cut.

    Filters name declared fields and are applied before pagination. Any package
    record declaration works here; no product-specific whitelist is required.
    """
    world.kernel.ensure_healthy()
    if (
        type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 1000
    ):
        raise PackageEvidenceError("offset >= 0 and 1 <= limit <= 1000 are required")
    where = {} if where is None else where
    if type(where) is not dict:
        raise PackageEvidenceError("where must be an object")
    with world.kernel._write_lock:
        if not world.ctx.has_system("plugins"):
            raise PackageEvidenceError("world has no content packages")
        runtime = world.get_system("plugins").instances.get(instance_id)
        if runtime is None or record_type not in runtime.record_schemas:
            raise PackageEvidenceError("unknown package instance or record type")
        schema = runtime.record_schemas[record_type]
        from lifeworld.plugins.record_commits import validate_committed

        try:
            validate_committed(runtime, record_type=record_type)
        except ValueError as exc:
            raise PackageEvidenceError(str(exc)) from exc
        unknown = set(where) - set(schema.get("properties", {}))
        if unknown:
            raise PackageEvidenceError(
                f"filter names undeclared fields: {sorted(unknown)}"
            )
        records = []
        for key, row in sorted(runtime.state["records"].get(record_type, {}).items()):
            validate_value(
                row["data"], schema, path=f"{instance_id}/{record_type}/{key}"
            )
            if type(row["revision"]) is not int or row["revision"] < 1:
                raise PackageEvidenceError("record has no valid committed revision")
            if all(row["data"].get(field) == value for field, value in where.items()):
                records.append(
                    {
                        "key": key,
                        "revision": row["revision"],
                        "data": deepcopy(row["data"]),
                        "origin": deepcopy(row["origin"]),
                    }
                )
        cut = {
            "event_store_position": world.kernel.event_store.position,
            "world_sec": world.clock.seconds(),
        }
        result = {
            "schema_id": "lifeworld.package-record-evidence",
            "package_id": runtime.package_id,
            "instance_id": instance_id,
            "record_type": record_type,
            "record_schema_digest": _digest(schema),
            "cut": cut,
            "matched_count": len(records),
            "offset": offset,
            "limit": limit,
            "records": records[offset : offset + limit],
        }
        return {**result, "evidence_digest": _digest(result)}
