"""Engine-owned runtime for untrusted declarative App Packages.

Task authors provide data and a small action description.  They do not provide
Python code, receive ``WorldContext``, or gain filesystem/network access.
"""

from __future__ import annotations

from copy import deepcopy
from functools import partial
from typing import Any

from ..core.base_app import BaseApp
from .package_schema import AppPackageError, AppPackageManifest, DeclarativeActionSpec


class DeclarativeApp(BaseApp):
    """Execute the current declarative collection/state-machine contract."""

    def __init__(
        self,
        runtime_context: Any,
        manifest: AppPackageManifest,
        initial_state: dict[str, Any] | None = None,
    ):
        super().__init__(runtime_context)
        self.app_id = manifest.app_id
        self.name = manifest.display_name
        self.description = manifest.category
        self.package_version = manifest.version
        self._package_manifest = manifest
        self._actions = {action.name: action for action in manifest.actions}
        state = deepcopy(initial_state or {})
        collections = state.get("collections", {})
        if not isinstance(collections, dict):
            raise AppPackageError(
                "declarative initial state collections must be an object"
            )
        if not all(
            isinstance(name, str) and isinstance(rows, list)
            for name, rows in collections.items()
        ):
            raise AppPackageError("declarative collections must map names to lists")
        self.collections: dict[str, list[dict[str, Any]]] = {}
        for name, rows in collections.items():
            if not all(isinstance(row, dict) for row in rows):
                raise AppPackageError(f"collection {name!r} must contain objects")
            self.collections[name] = deepcopy(rows)
        missing_public = set(manifest.interaction.public_collections) - set(
            self.collections
        )
        if missing_public:
            raise AppPackageError(
                "declarative public collections have no runtime owner: "
                f"{sorted(missing_public)}"
            )

    def public_view(self) -> dict[str, list[dict[str, Any]]]:
        """Return only collections and fields declared by Product Contract."""
        result: dict[str, list[dict[str, Any]]] = {}
        for collection in self._package_manifest.interaction.public_collections:
            fields: set[str] = set()
            for action in self._package_manifest.actions:
                if action.collection != collection:
                    continue
                operation = self._package_manifest.interaction.operation(action.name)
                fields.update(operation.view_model)
            if not fields:
                raise AppPackageError(
                    f"public collection {collection!r} has no declared view fields"
                )
            if collection not in self.collections:
                raise AppPackageError(
                    f"public collection {collection!r} has no runtime owner"
                )
            result[collection] = [
                {key: deepcopy(value) for key, value in row.items() if key in fields}
                for row in self.collections[collection]
            ]
        return result

    def __getattr__(self, name: str):
        actions = self.__dict__.get("_actions", {})
        action = actions.get(name)
        if action is None:
            raise AttributeError(name)
        return partial(self._execute_action, action)

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": f"{self.app_id}.{action.name}",
                "description": action.description,
                "input_schema": deepcopy(action.input_schema),
            }
            for action in self._actions.values()
        ]

    def _execute_action(
        self, action: DeclarativeActionSpec, **payload: Any
    ) -> dict[str, Any]:
        self._validate_payload(action.input_schema, payload)
        if action.kind == "kernel":
            from ..authoring.program import execute_program

            port = self.ctx.kernel_port
            return execute_program(
                action.program,
                payload=payload,
                configuration=port.binding.get("configuration", {}),
                binding=port.binding,
                clock=self.ctx.clock,
                port=port,
            )
        rows = self.collections.get(action.collection)
        if rows is None:
            raise KeyError(action.collection)
        if action.kind == "list":
            return {action.collection: deepcopy(rows)}

        identity = payload.get(action.id_field)
        row = next(
            (item for item in rows if item.get(action.id_field) == identity), None
        )
        if row is None:
            raise KeyError(identity)
        if action.kind == "get":
            return {"item": deepcopy(row)}
        if action.kind == "set_status":
            row[action.status_field] = action.status_value
            return deepcopy(row)
        raise AppPackageError(f"unsupported declarative action: {action.kind}")

    @staticmethod
    def _validate_payload(schema: dict[str, Any], payload: dict[str, Any]) -> None:
        from ..authoring.schema import validate_value

        validate_value(payload, schema, path="action/input")


class DeclarativeRuntimeContext:
    """Minimal host services visible to the engine-owned declarative runtime."""

    def __init__(self, clock: Any, kernel_port: Any = None):
        self.clock = clock
        self.kernel_port = kernel_port
