"""One World's sparse changes over immutable, indexed business datasets.

SQLite owns the read indexes, not the commit protocol. Every runtime change is
reduced from a Kernel event; write failures invalidate the World. Durable
snapshots contain artifact locks and the world delta, never the base tables.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
import sqlite3

from worldengine_sdk import PluginError, Record
from worldengine_sdk.datasets import DatasetPage
from lifeworld.core.base_system import BaseSystem
from lifeworld.core.event_contracts import AudienceContract, CAUSAL_ROLE_INTERNAL
from lifeworld.core.events import Event
from lifeworld.kernel.commands import CommandPlan
from lifeworld.kernel.registry import CommandRejected


def _json(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def _equal(left, right):
    # JSON number accepts both integer and fractional representations; booleans
    # remain a distinct business value despite Python's True == 1 behavior.
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    return type(left) is type(right) and left == right


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _quote(value):
    return '"' + value.replace('"', '""') + '"'


def _expression(field):
    # This literal is shared with the artifact producer's expression indexes.
    from .schema import sqlite_expression

    return sqlite_expression(field)


def _pointer(row, path):
    from .schema import pointer

    try:
        return pointer(row, path)
    except ValueError as exc:
        raise PluginError("dataset_reference_field", str(exc), path=path) from exc


class _Table:
    def __init__(self, connection, descriptor):
        self.connection, self.descriptor = connection, descriptor
        self.base = descriptor["sqlite_table"]
        self.layers = {name: name + "_" + self.base for name in ("task", "delta")}
        for table in self.layers.values():
            connection.execute(
                f"CREATE TEMP TABLE {_quote(table)} (key TEXT PRIMARY KEY, data TEXT, revision INTEGER NOT NULL)"
            )
            indexes = list(descriptor.get("indexes", []))
            indexes.extend(descriptor.get("unique", []))
            indexes.extend(
                foreign["fields"] for foreign in descriptor.get("foreign_keys", [])
            )
            if descriptor.get("partition_by"):
                indexes.append(descriptor["partition_by"])
            indexes = list(dict.fromkeys(tuple(fields) for fields in indexes))
            for number, fields in enumerate(indexes):
                expressions = [_expression(field) for field in fields]
                expressions.append('"key"')
                connection.execute(
                    f"CREATE INDEX temp.{_quote(table + '_' + str(number))} ON {_quote(table)} ({','.join(expressions)})"
                )

    def layer_row(self, layer, key):
        row = self.connection.execute(
            f"SELECT data,revision FROM {_quote(self.layers[layer])} WHERE key=?",
            (key,),
        ).fetchone()
        return (
            None
            if row is None
            else (json.loads(row[0]) if row[0] is not None else None, row[1])
        )

    def read(self, key):
        for layer in ("delta", "task"):
            row = self.layer_row(layer, key)
            if row is not None:
                return row
        row = self.connection.execute(
            f"SELECT data FROM {_quote(self.base)} WHERE key=?", (key,)
        ).fetchone()
        return None if row is None else (json.loads(row[0]), 0)

    def write(self, layer, key, row):
        table = _quote(self.layers[layer])
        if row is None:
            self.connection.execute(f"DELETE FROM {table} WHERE key=?", (key,))
        else:
            data, revision = row
            self.connection.execute(
                f"INSERT INTO {table}(key,data,revision) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data,revision=excluded.revision",
                (key, None if data is None else _json(data), revision),
            )

    def query(self, where, *, after=None, limit=None, count=False):
        conditions, parameters = ["data IS NOT NULL"], []
        primary = self.descriptor["primary_key"]
        for field, value in sorted(where.items()):
            expression = '"key"' if field == primary else _expression(field)
            conditions.append(expression + " IS ?")
            parameters.append(value)
        if after is not None:
            conditions.append('"key">?')
            parameters.append(after)
        statements, arguments = [], []
        sources = [
            (self.base, "base", "0"),
            (self.layers["task"], "task", "revision"),
            (self.layers["delta"], "delta", "revision"),
        ]
        for table, layer, revision in sources:
            predicates = list(conditions)
            for shadow in (
                ("task", "delta")
                if layer == "base"
                else ("delta",)
                if layer == "task"
                else ()
            ):
                predicates.append(
                    f"NOT EXISTS(SELECT 1 FROM {_quote(self.layers[shadow])} s WHERE s.key=r.key)"
                )
            selection = "COUNT(*) AS n" if count else f"key,data,{revision} AS revision"
            statements.append(
                f"SELECT {selection} FROM {_quote(table)} r WHERE "
                + " AND ".join(predicates)
            )
            arguments.extend(parameters)
        query = " UNION ALL ".join(statements)
        if count:
            query = "SELECT SUM(n) FROM (" + query + ")"
        else:
            query = "SELECT key,data,revision FROM (" + query + ") ORDER BY key"
            if limit is not None:
                query += " LIMIT ?"
                arguments.append(limit)
        return self.connection.execute(query, arguments)


class DatasetSystem(BaseSystem):
    name = "datasets"

    def __init__(self, ctx, data_plan, *, authority_exists=None):
        super().__init__(ctx)
        from .artifacts import load_artifact, resolve_dataset

        self.artifacts, self.tables, self.connections = {}, {}, []
        self.authority_exists = authority_exists
        self.views = deepcopy(data_plan["views"])
        self._dirty = {}
        locks = []
        try:
            for lock in data_plan["datasets"]:
                artifact = (
                    load_artifact(lock["path"], expected_digest=lock["artifact_digest"])
                    if lock.get("path")
                    else resolve_dataset(
                        lock["ref"], expected_digest=lock["artifact_digest"]
                    )
                )
                if (
                    artifact.ref != lock["ref"]
                    or artifact.source_digest != lock["source_digest"]
                ):
                    raise PluginError("dataset_lock_mismatch", lock["ref"])
                if artifact.dataset_id in self.artifacts:
                    raise PluginError("duplicate_dataset", artifact.dataset_id)
                self.artifacts[artifact.dataset_id] = artifact
                locks.append(artifact.lock())
                database = artifact.root / artifact.manifest["database"]["path"]
                connection = sqlite3.connect(
                    database.as_uri() + "?mode=ro&immutable=1",
                    uri=True,
                    check_same_thread=False,
                    isolation_level=None,
                )
                self.connections.append(connection)
                for name, descriptor in artifact.tables.items():
                    self.tables[(artifact.dataset_id, name)] = _Table(
                        connection, descriptor
                    )
            self.locks = sorted(locks, key=lambda lock: lock["ref"])
            self.plan_digest = _digest(
                dict(
                    datasets=self.locks,
                    views=self.views,
                    overlay=data_plan["overlay"],
                    content_digest=data_plan["content_digest"],
                )
            )
            for artifact in self.artifacts.values():
                for dependency in artifact.manifest["dependencies"]:
                    if not any(
                        lock["ref"] == dependency["ref"]
                        and lock["artifact_digest"] == dependency["artifact_digest"]
                        for lock in self.locks
                    ):
                        raise PluginError(
                            "dataset_dependency_missing", dependency["ref"]
                        )
            self._validate_views()
            for number, operation in enumerate(data_plan["overlay"]):
                self._opening_change(operation, number)
            authority_scopes = set()
            for views in self.views.values():
                for view in views.values():
                    dataset_id, name = view["dataset_id"], view["table"]
                    table = self._table(dataset_id, name)
                    scope = _json([dataset_id, name, view.get("where", {})])
                    if (
                        table.descriptor.get("authority_refs")
                        and scope not in authority_scopes
                    ):
                        authority_scopes.add(scope)
                        for key, data, _revision in table.query(view.get("where", {})):
                            self._validate_references(
                                dataset_id, name, key, json.loads(data)
                            )
            self.validate_commit()
        except Exception:
            self.close()
            raise

    def close(self):
        for connection in self.connections:
            connection.close()
        self.connections.clear()

    def register(self):
        self.ctx.bus.contracts.register_extension_owner(self.name)
        fields = dict(
            dataset_id=("string",),
            table=("string",),
            key=("string",),
            data=("object", "null"),
            revision=("integer",),
        )
        self.ctx.bus.contracts.register_internal(
            "DatasetRecordChanged",
            required=tuple(fields),
            properties=fields,
            categories=("system",),
            producer_systems=(self.name,),
            consumer_systems=(self.name,),
            causal_role=CAUSAL_ROLE_INTERNAL,
            projectable=False,
            audience=AudienceContract(),
            allow_extra=False,
        )
        self.ctx.bus.subscribe(
            "DatasetRecordChanged", self._on_changed, subscriber_name=self.name
        )
        self.ctx.kernel.registry.register_command(
            "dataset.record.change", self._plan_change
        )
        self.ctx.kernel.registry.register_commit_validator(
            "datasets.constraints", self.validate_commit
        )

    def _table(self, dataset_id, name):
        try:
            return self.tables[(dataset_id, name)]
        except KeyError as exc:
            raise PluginError(
                "dataset_table_not_found", f"{dataset_id}/{name}"
            ) from exc

    def bound_view(self, owner_key, alias):
        view = self.views.get(owner_key, {}).get(alias)
        if view is None:
            raise PluginError("dataset_view_not_bound", f"{owner_key}/{alias}")
        return deepcopy(view)

    def aliases(self, owner_key):
        return tuple(sorted(self.views.get(owner_key, {})))

    def _validate_views(self):
        for owner, views in self.views.items():
            for alias, view in views.items():
                table = self._table(view["dataset_id"], view["table"])
                self._filters(table, view.get("where", {}))
                fields = view.get("fields", "*")
                if fields != "*" and (
                    not isinstance(fields, list)
                    or not set(fields) <= set(table.descriptor["schema"]["properties"])
                ):
                    raise PluginError(
                        "dataset_view_fields",
                        f"{owner}/{alias}: unknown projected fields",
                    )
                if not isinstance(view.get("writable"), bool):
                    raise PluginError(
                        "dataset_view_writable",
                        f"{owner}/{alias}: explicit writable boolean required",
                    )

    @staticmethod
    def _filters(table, where, *, visible="*"):
        if type(where) is not dict:
            raise PluginError(
                "dataset_filter_type",
                "where must be an object of indexed equality filters",
            )
        from .schema import DatasetError, validate_field_value

        descriptor = table.descriptor
        indexed = {descriptor["primary_key"]}
        for group in [
            *descriptor.get("indexes", []),
            *descriptor.get("unique", []),
            descriptor.get("partition_by", []),
        ]:
            indexed.update(group)
        for foreign in descriptor.get("foreign_keys", []):
            indexed.update(foreign["fields"])
        for field, value in where.items():
            if field not in indexed:
                raise PluginError(
                    "dataset_filter_not_indexed",
                    f"{field}: declare an index before querying this field",
                )
            if visible != "*" and field not in visible:
                raise PluginError("dataset_field_not_visible", field)
            if type(value) not in (str, int, float, bool, type(None)):
                raise PluginError(
                    "dataset_filter_type",
                    f"{field}: equality filters require scalar values",
                )
            try:
                validate_field_value(
                    value,
                    descriptor["schema"]["properties"][field],
                    path="where/" + field,
                )
            except DatasetError as exc:
                raise PluginError(exc.code, str(exc), path=exc.path) from exc

    def _selection(self, owner, alias, where):
        view = self.bound_view(owner, alias)
        table = self._table(view["dataset_id"], view["table"])
        self._filters(table, where, visible=view.get("fields", "*"))
        scope = view.get("where", {})
        if any(
            field in where and not _equal(where[field], value)
            for field, value in scope.items()
        ):
            raise PluginError(
                "dataset_scope_mismatch",
                f"{owner}/{alias}: filter conflicts with the bound business scope",
            )
        return view, table, {**scope, **where}

    @staticmethod
    def _public(view, key, row):
        if row is None or row[0] is None:
            return None
        data, revision = row
        if any(
            not _equal(data.get(field), value)
            for field, value in view.get("where", {}).items()
        ):
            return None
        fields = view.get("fields", "*")
        return Record(
            key,
            deepcopy(
                data
                if fields == "*"
                else {field: data[field] for field in fields if field in data}
            ),
            revision,
        )

    def get(self, owner, alias, key):
        self.ctx.kernel.ensure_healthy()
        self._key(key)
        view = self.bound_view(owner, alias)
        with self.ctx.kernel._write_lock:
            return self._public(
                view, key, self._table(view["dataset_id"], view["table"]).read(key)
            )

    def list(self, owner, alias, *, where=None, limit=100, cursor=None):
        self.ctx.kernel.ensure_healthy()
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise PluginError("dataset_page_limit", "limit must be between 1 and 1000")
        view, table, where = self._selection(
            owner, alias, {} if where is None else where
        )
        identity = _digest([self.plan_digest, owner, alias, where])
        after = None
        if cursor is not None:
            try:
                token = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if token["scope"] != identity or type(token["key"]) is not str:
                    raise ValueError("cursor belongs to a different view or filter")
                after = token["key"]
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise PluginError("dataset_cursor_invalid", str(exc)) from exc
        with self.ctx.kernel._write_lock:
            rows = table.query(where, after=after, limit=limit + 1).fetchall()
        items = tuple(
            self._public(view, key, (json.loads(data), revision))
            for key, data, revision in rows[:limit]
        )
        next_cursor = (
            base64.urlsafe_b64encode(
                _json(dict(scope=identity, key=rows[limit - 1][0])).encode()
            ).decode()
            if len(rows) > limit
            else None
        )
        return DatasetPage(items, next_cursor)

    def count(self, owner, alias, *, where=None):
        self.ctx.kernel.ensure_healthy()
        _view, table, where = self._selection(
            owner, alias, {} if where is None else where
        )
        with self.ctx.kernel._write_lock:
            return table.query(where, count=True).fetchone()[0]

    def read_asset(self, owner, alias, key, *, field, asset_id=None):
        view = self.bound_view(owner, alias)
        record = self.get(owner, alias, key)
        if record is None:
            raise PluginError("dataset_record_not_found", key)
        descriptor = self._table(view["dataset_id"], view["table"]).descriptor
        declarations = [
            item for item in descriptor.get("asset_refs", []) if item["path"] == field
        ]
        if len(declarations) != 1:
            raise PluginError(
                "dataset_asset_field", f"{field}: not a declared asset reference"
            )
        value = _pointer(record.data, field)
        references = value if declarations[0]["cardinality"] == "many" else [value]
        references = [
            reference for reference in references or [] if reference is not None
        ]
        if asset_id is None and len(references) == 1:
            asset_id = references[0]
        if asset_id not in references:
            raise PluginError(
                "dataset_asset_reference",
                "Select an asset referenced by this visible row",
            )
        artifact = self.artifacts[view["dataset_id"]]
        asset = artifact.manifest["assets"][asset_id]
        content = (artifact.root / asset["path"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != asset["sha256"]:
            raise PluginError("dataset_asset_digest", asset_id)
        return content

    @staticmethod
    def _key(key):
        if type(key) is not str or not key:
            raise PluginError(
                "dataset_key_invalid", "Dataset keys must be nonempty strings"
            )

    def _validated_row(self, dataset_id, name, key, data):
        from .schema import validate_record

        table = self._table(dataset_id, name)
        path = f"datasets/{dataset_id}/{name}/{key}"
        try:
            validate_record(data, table.descriptor, path=path)
        except ValueError as exc:
            raise PluginError(
                getattr(exc, "code", "dataset_record_invalid"),
                str(exc),
                path=getattr(exc, "path", path),
            ) from exc
        if data[table.descriptor["primary_key"]] != key:
            raise PluginError("dataset_key_mismatch", path)
        self._validate_references(dataset_id, name, key, data)

    def _validate_references(self, dataset_id, name, key, data):
        table = self._table(dataset_id, name)
        path = f"datasets/{dataset_id}/{name}/{key}"
        for declaration in table.descriptor.get("authority_refs", []):
            value = _pointer(data, declaration["path"])
            refs = value if declaration["cardinality"] == "many" else [value]
            present = [reference for reference in refs or [] if reference is not None]
            if any(
                type(reference) is not str or not reference for reference in present
            ) or len(set(present)) != len(present):
                raise PluginError(
                    "dataset_reference_invalid",
                    f"{path}{declaration['path']}: references must be distinct nonempty IDs or null",
                )
            for reference in present:
                if reference is None:
                    continue
                if self.authority_exists is None or not self.authority_exists(
                    declaration["target_kind"], reference
                ):
                    raise PluginError(
                        "dataset_authority_reference",
                        f"{path}{declaration['path']}: unknown {declaration['target_kind']} {reference!r}",
                        path=path + declaration["path"],
                    )
        assets = self.artifacts[dataset_id].manifest.get("assets", {})
        for declaration in table.descriptor.get("asset_refs", []):
            value = _pointer(data, declaration["path"])
            refs = value if declaration["cardinality"] == "many" else [value]
            present = [reference for reference in refs or [] if reference is not None]
            if any(
                type(reference) is not str or not reference for reference in present
            ) or len(set(present)) != len(present):
                raise PluginError(
                    "dataset_reference_invalid",
                    f"{path}{declaration['path']}: references must be distinct nonempty IDs or null",
                )
            for reference in present:
                if reference is not None and reference not in assets:
                    raise PluginError(
                        "dataset_asset_reference",
                        f"{path}{declaration['path']}: unknown asset {reference!r}",
                    )

    def _prepare(
        self, dataset_id, name, key, operation, data, expected_revision, *, view=None
    ):
        self._key(key)
        table = self._table(dataset_id, name)
        previous = table.read(key)
        exists = previous is not None and previous[0] is not None
        if operation not in {"insert", "update", "delete"}:
            raise PluginError("dataset_operation_invalid", str(operation))
        if operation == "insert" and exists:
            raise PluginError("dataset_record_exists", key)
        if operation != "insert" and not exists:
            raise PluginError("dataset_record_not_found", key)
        if expected_revision is not None and (
            type(expected_revision) is not int
            or previous is None
            or previous[1] != expected_revision
        ):
            raise PluginError(
                "dataset_revision_conflict",
                f"{key}: expected {expected_revision}, actual {None if previous is None else previous[1]}",
            )
        if exists and view is not None and self._public(view, key, previous) is None:
            raise PluginError("dataset_scope_mismatch", key)
        if operation == "delete":
            candidate = None
        else:
            if type(data) is not dict:
                raise PluginError(
                    "dataset_record_invalid", f"{key}: data must be an object"
                )
            if (
                view is not None
                and view.get("fields", "*") != "*"
                and set(data) - set(view["fields"])
            ):
                raise PluginError(
                    "dataset_field_not_visible",
                    f"{key}: write contains fields outside this view",
                )
            candidate = {
                **(previous[0] if operation == "update" else {}),
                **deepcopy(data),
            }
            candidate.setdefault(table.descriptor["primary_key"], key)
            if view is not None:
                for field, value in view.get("where", {}).items():
                    if field in candidate and not _equal(candidate[field], value):
                        raise PluginError(
                            "dataset_scope_mismatch",
                            f"{key}/{field}: write would leave the bound scope",
                        )
                    candidate[field] = value
            self._validated_row(dataset_id, name, key, candidate)
        return candidate, (previous[1] + 1 if previous else 1)

    def _opening_change(self, operation, number):
        dataset_id, name, key = (
            operation["dataset_id"],
            operation["table"],
            operation["key"],
        )
        table = self._table(dataset_id, name)
        before = table.read(key)
        try:
            row = self._prepare(
                dataset_id,
                name,
                key,
                operation["operation"],
                operation.get("data"),
                operation.get("expected_revision"),
            )
        except PluginError as exc:
            raise PluginError(
                exc.code, f"overlay/{number}: {exc}", path=f"overlay/{number}"
            ) from exc
        self._dirty.setdefault((dataset_id, name, key), before)
        table.write("task", key, row)

    def _plan_change(self, command):
        value = command.payload
        try:
            view = self.bound_view(value["owner_key"], value["alias"])
            if not view["writable"]:
                raise PluginError("dataset_view_read_only", value["alias"])
            data, revision = self._prepare(
                view["dataset_id"],
                view["table"],
                value["key"],
                value["operation"],
                value["data"],
                value["expected_revision"],
                view=view,
            )
        except PluginError as exc:
            raise CommandRejected(exc.code, str(exc)) from exc
        event = dict(
            dataset_id=view["dataset_id"],
            table=view["table"],
            key=value["key"],
            data=data,
            revision=revision,
        )
        result = self._public(view, value["key"], (data, revision))
        return CommandPlan(
            events=(Event("DatasetRecordChanged", event),),
            result=dict(
                key=value["key"],
                data=None if result is None else result.data,
                revision=revision,
            ),
            changed_refs=(
                f"dataset:{view['dataset_id']}:{view['table']}:{value['key']}",
            ),
        )

    def _on_changed(self, event):
        row = event.payload
        identity = row["dataset_id"], row["table"], row["key"]
        table = self._table(*identity[:2])
        previous = table.read(identity[2])
        expected = previous[1] + 1 if previous else 1
        if row["revision"] != expected:
            raise ValueError(
                f"dataset replay revision mismatch: {identity}: expected {expected}"
            )
        self._dirty.setdefault(identity, previous)
        table.write("delta", identity[2], (deepcopy(row["data"]), row["revision"]))

    def _target(self, dataset_id, declaration):
        ref = declaration.get("dataset_ref")
        if ref is not None:
            matches = [
                key for key, artifact in self.artifacts.items() if artifact.ref == ref
            ]
            if len(matches) != 1:
                raise PluginError("dataset_dependency_missing", ref)
            dataset_id = matches[0]
        return dataset_id, declaration["table"]

    def validate_commit(self):
        """Validate affected rows and incoming references after all write steps."""
        try:
            for (dataset_id, name, key), _before in self._dirty.items():
                table = self._table(dataset_id, name)
                current = table.read(key)
                if current is None or current[0] is None:
                    continue
                data = current[0]
                self._validated_row(dataset_id, name, key, data)
                for fields in table.descriptor.get("unique", []):
                    where = {field: data.get(field) for field in fields}
                    if any(value is None for value in where.values()):
                        continue
                    if table.query(where, count=True).fetchone()[0] > 1:
                        raise PluginError(
                            "dataset_unique_conflict",
                            f"{dataset_id}/{name}/{key}: duplicate {fields}",
                        )
                for foreign in table.descriptor.get("foreign_keys", []):
                    values = [data.get(field) for field in foreign["fields"]]
                    if any(value is None for value in values):
                        continue
                    target = self._table(*self._target(dataset_id, foreign))
                    where = dict(zip(foreign["target_fields"], values))
                    if target.query(where, count=True).fetchone()[0] != 1:
                        raise PluginError(
                            "dataset_foreign_key",
                            f"{dataset_id}/{name}/{key}: missing or ambiguous target for {foreign['fields']}",
                        )
            for (source_id, source_name), source in self.tables.items():
                for foreign in source.descriptor.get("foreign_keys", []):
                    target_id, target_name = self._target(source_id, foreign)
                    target = self._table(target_id, target_name)
                    for (changed_id, changed_name, key), before in self._dirty.items():
                        if (
                            (changed_id, changed_name) != (target_id, target_name)
                            or before is None
                            or before[0] is None
                        ):
                            continue
                        values = [
                            before[0].get(field) for field in foreign["target_fields"]
                        ]
                        if any(value is None for value in values):
                            continue
                        if (
                            target.query(
                                dict(zip(foreign["target_fields"], values)), count=True
                            ).fetchone()[0]
                            == 0
                        ):
                            if source.query(
                                dict(zip(foreign["fields"], values)), count=True
                            ).fetchone()[0]:
                                raise PluginError(
                                    "dataset_foreign_key",
                                    f"{target_id}/{target_name}/{key}: still referenced by {source_id}/{source_name} fields {foreign['fields']}",
                                )
        except PluginError as exc:
            raise CommandRejected(exc.code, str(exc)) from exc
        self._dirty.clear()



    def snapshot(self):
        delta = []
        for (dataset_id, name), table in sorted(self.tables.items()):
            for key, data, revision in table.connection.execute(
                f"SELECT key,data,revision FROM {_quote(table.layers['delta'])} ORDER BY key"
            ):
                delta.append(
                    dict(
                        dataset_id=dataset_id,
                        table=name,
                        key=key,
                        data=None if data is None else json.loads(data),
                        revision=revision,
                    )
                )
        return dict(
            locks=deepcopy(self.locks), plan_digest=self.plan_digest, delta=delta
        )

    def restore(self, state):
        if (
            set(state) != {"locks", "plan_digest", "delta"}
            or state["locks"] != self.locks
            or state["plan_digest"] != self.plan_digest
        ):
            raise ValueError(
                "Dataset snapshot requires the identical artifact locks, Task overlay and views"
            )
        for table in self.tables.values():
            table.connection.execute(f"DELETE FROM {_quote(table.layers['delta'])}")
        self._dirty.clear()
        seen = set()
        for row in state["delta"]:
            identity = row["dataset_id"], row["table"], row["key"]
            if (
                identity in seen
                or type(row["revision"]) is not int
                or row["revision"] < 1
            ):
                raise ValueError(f"Invalid dataset delta snapshot row: {identity}")
            seen.add(identity)
            table = self._table(*identity[:2])
            self._dirty[identity] = table.read(identity[2])
            baseline = self._dirty[identity]
            if baseline is not None and row["revision"] <= baseline[1]:
                raise ValueError(
                    f"Dataset delta revision does not follow Task opening state: {identity}"
                )
            table.write("delta", identity[2], (deepcopy(row["data"]), row["revision"]))
        self.validate_commit()


def install_datasets(world, data_plan, *, authority_exists=None):
    if world.ctx.has_system("datasets"):
        raise ValueError("Dataset plan is already installed")
    return world.register_system(
        DatasetSystem(world.ctx, data_plan, authority_exists=authority_exists)
    )
