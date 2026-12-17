"""Package-owned JSON records, persisted through canonical Kernel events."""

from copy import deepcopy

from worldengine_sdk import PluginError, Record
from lifeworld.authoring.schema import validate_value


class Records:
    def __init__(self, context, writable=False):
        self.context, self.writable = context, writable

    def _table(self, name):
        runtime = self.context.runtime
        if name not in runtime.record_schemas:
            raise PluginError(
                "undeclared_record", f"Record type {name!r} is not declared"
            )
        return runtime.state["records"].get(name, {})

    def get(self, name, key):
        row = self._table(name).get(str(key))
        if row is None:
            raise PluginError("record_not_found", f"{name}/{key}")
        return Record(str(key), deepcopy(row["data"]), row["revision"])

    def list(self, name, *, offset=0, limit=100, where=None):
        if (
            type(offset) is not int
            or type(limit) is not int
            or offset < 0
            or not 1 <= limit <= 1000
        ):
            raise PluginError(
                "invalid_pagination", "offset >= 0 and 1 <= limit <= 1000 are required"
            )
        table = self._table(name)
        if where is not None and not isinstance(where, dict):
            raise PluginError(
                "invalid_filter",
                "where must be a mapping of record field names to values",
            )
        keys = [
            key
            for key in sorted(table)
            if all(
                table[key]["data"].get(field) == value
                for field, value in (where or {}).items()
            )
        ][offset : offset + limit]
        return [
            Record(key, deepcopy(table[key]["data"]), table[key]["revision"])
            for key in keys
        ]

    def _write(self, operation, name, key, data=None, expected_revision=None):
        if not self.writable:
            raise PluginError("read_only", "Modify records inside ctx.transaction()")
        self.context.require_transaction()
        table = self._table(name)
        key = str(key)
        if not key:
            raise PluginError("invalid_record_key", "Record key cannot be empty")
        prior = table.get(key)
        if operation == "insert" and prior is not None:
            raise PluginError("record_exists", f"{name}/{key}")
        if operation in {"update", "delete"} and prior is None:
            raise PluginError("record_not_found", f"{name}/{key}")
        if (
            expected_revision is not None
            and (prior or {}).get("revision", 0) != expected_revision
        ):
            raise PluginError(
                "revision_conflict", f"Stale record revision: {name}/{key}"
            )
        value = deepcopy(data)
        if operation != "delete":
            if operation == "update":
                value = {**deepcopy(prior["data"]), **value}
            validate_value(
                value,
                self.context.runtime.record_schemas[name],
                path=f"records/{name}/{key}",
            )
        evidence = self.context.runtime.record_evidence.get(name)
        if evidence is not None:
            evidence.validate_write(prior, value, operation)
        path = ["records", name, key]
        if operation == "delete":
            change = dict(path=path, operation="delete")
        else:
            from .record_commits import write_origin

            record = dict(
                data=value,
                revision=(prior or {}).get("revision", 0) + 1,
                origin=write_origin(self.context),
            )
            if evidence is not None:
                record["evidence_versions"] = {
                    **deepcopy((prior or {}).get("evidence_versions", {})),
                    str(record["revision"]): deepcopy(value),
                }
            if name not in self.context.runtime.state["records"]:
                change = dict(
                    path=["records", name], operation="set", value={key: record}
                )
            else:
                change = dict(path=path, operation="set", value=record)
        self.context._apply_changes([change])
        return None if operation == "delete" else self.get(name, key)

    def evidence(self, name, key):
        """Return a reference, without resampling or accepting the claim."""
        adapter = self.context.runtime.record_evidence.get(name)
        if adapter is None:
            raise PluginError("undeclared_record_evidence", name)
        row = self.get(name, key)
        return dict(
            kind=adapter.kind,
            ref=row.key,
            version=row.revision,
            issuer_ref=self.context.runtime._background_actor_id(),
        )

    def insert(self, name, key, data):
        return self._write("insert", name, key, data)

    def update(self, name, key, data, *, expected_revision=None):
        return self._write("update", name, key, data, expected_revision)

    def upsert(self, name, key, data, *, expected_revision=None):
        return self._write("upsert", name, key, data, expected_revision)

    def delete(self, name, key, *, expected_revision=None):
        return self._write("delete", name, key, expected_revision=expected_revision)


def apply_changes(state, changes):
    for change in changes:
        path = change["path"]
        if not path:
            raise ValueError("Package state root cannot be replaced")
        parent = state
        for key in path[:-1]:
            parent = parent[key]
        if change["operation"] == "delete":
            del parent[path[-1]]
        elif change["operation"] == "set":
            parent[path[-1]] = deepcopy(change["value"])
        else:
            raise ValueError("Unknown package state operation")
