"""Bound, paginated private business data supplied by the current World.

Read through ``ctx.datasets.view('customers')``. Within a plugin transaction,
``tx.datasets.view('customers')`` also offers insert, update and delete. Keys
are stable strings; revisions cover both task opening changes and runtime
changes. Lists are ordered by key and return an opaque continuation cursor.
"""

from dataclasses import dataclass

from worldengine_sdk import PluginError, Record


@dataclass(frozen=True)
class DatasetPage:
    items: tuple[Record, ...]
    next_cursor: str | None


class Datasets:
    def __init__(
        self, world_context, *, owner_key, transaction=None, require_transaction=None
    ):
        self._context = world_context
        self._owner_key = owner_key
        self._transaction = transaction
        self._require_transaction = require_transaction

    def view(self, alias):
        if not self._context.has_system("datasets"):
            raise PluginError(
                "datasets_unavailable", "No dataset plan is installed in this World"
            )
        system = self._context.get_system("datasets")
        system.bound_view(self._owner_key, alias)
        return DatasetView(self, alias)


class DatasetView:
    def __init__(self, datasets, alias):
        self._datasets, self._alias = datasets, alias

    @property
    def _system(self):
        return self._datasets._context.get_system("datasets")

    def get(self, key):
        return self._system.get(self._datasets._owner_key, self._alias, key)

    def list(self, *, where=None, limit=100, cursor=None):
        return self._system.list(
            self._datasets._owner_key,
            self._alias,
            where={} if where is None else where,
            limit=limit,
            cursor=cursor,
        )

    def count(self, *, where=None):
        return self._system.count(
            self._datasets._owner_key, self._alias, where={} if where is None else where
        )

    def read_asset(self, key, *, field, asset_id=None):
        """Read immutable bytes referenced by a visible row's declared field.

        Use ctx.files.put to expose these bytes as a normal application file.
        """
        return self._system.read_asset(
            self._datasets._owner_key, self._alias, key, field=field, asset_id=asset_id
        )

    def insert(self, key, data):
        return self._write("insert", key, data)

    def update(self, key, data, *, expected_revision=None):
        """Merge provided fields with the current row, preserving hidden fields."""
        return self._write("update", key, data, expected_revision)

    def delete(self, key, *, expected_revision=None):
        return self._write("delete", key, None, expected_revision)

    def _write(self, operation, key, data, expected_revision=None):
        datasets = self._datasets
        if datasets._transaction is None:
            raise PluginError(
                "transaction_required", "Dataset writes require tx.datasets"
            )
        datasets._require_transaction()
        from lifeworld.kernel.commands import CommandEnvelope

        result = datasets._transaction.command(
            CommandEnvelope(
                "dataset.record.change",
                dict(
                    owner_key=datasets._owner_key,
                    alias=self._alias,
                    operation=operation,
                    key=key,
                    data=data,
                    expected_revision=expected_revision,
                ),
                source="system:datasets",
            )
        )
        if result["data"] is None:
            return None
        return Record(result["key"], result["data"], result["revision"])
