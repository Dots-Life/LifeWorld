"""WorldMCPService — the single-process shared-world service layer.

Architecture decision (P0.2): **one process holds one World; all apps are
exposed as tool namespaces behind one service.** Rationale (see doc/06):

- Systems communicate through an in-memory event bus, so they MUST live in one
  process to share state cheaply and deterministically. Splitting each app into
  its own container would force cross-process state sync (Redis/gRPC) and break
  the determinism guarantee for little benefit at benchmark scale.
- Harbor isolates tasks by running **one container per task**, each with its own
  frozen snapshot. That already gives us per-task isolation; within a task, one
  shared-world process is exactly right.
- Multiple apps are namespaced by tool name (`travel.search_hotels`,
  `bank.pay`, …), so a single MCP endpoint can serve the whole world. If a
  harness prefers one MCP server per app, the same service can be pointed at a
  filtered tool subset — no code change to systems/apps.

This module is transport-agnostic: it turns tool names + argument dicts into
results. The stdio/JSON-RPC MCP framing lives in ``mcp_server.py``.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..apps.platform import AppCommand, AppCommandError, AppServiceAdapter
from ..core.runtime_coordinator import WorldRuntimeCoordinator
from ..core.world import World


class ToolError(Exception):
    """Raised when a public client request is invalid or unavailable."""

    def __init__(
        self, message: str, *, code: str = "invalid_request", status: int = 400
    ):
        super().__init__(message)
        self.code = code
        self.status = int(status)


class AppRendererProtocol:
    """Narrow typed boundary available to one App renderer.

    The object deliberately exposes no World, App, Adapter, System, or Kernel
    handle. Every state read is either a declared query, the exact public
    projection, or the explicit client observation; every write is a declared
    Product Contract operation.
    """

    __slots__ = ("__service", "_app_id", "_manifest", "_operations")

    def __init__(self, service: "WorldMCPService", app_id: str):
        self.__service = service
        self._app_id = app_id
        self._manifest = service.adapter.package(app_id)
        self._operations = {
            operation.name: operation
            for operation in self._manifest.interaction.operations
        }
        tool_actions = {
            name.split(".", 1)[1]
            for name in service.tool_names()
            if name.startswith(f"{app_id}.")
        }
        if tool_actions != set(self._operations):
            raise RuntimeError(
                f"{app_id} renderer protocol mismatch: "
                f"missing={sorted(set(self._operations) - tool_actions)} "
                f"unknown={sorted(tool_actions - set(self._operations))}"
            )

    @property
    def app_id(self) -> str:
        return self._app_id

    @property
    def manifest(self):
        return self._manifest

    def operation_schemas(self) -> dict[str, dict[str, Any]]:
        return {
            name: {
                "name": f"{self._app_id}.{name}",
                "input_schema": deepcopy(operation.input_schema),
            }
            for name, operation in self._operations.items()
        }

    def execute(
        self,
        action: str,
        arguments: dict[str, Any] | None,
        *,
        request_id: str = "",
    ) -> dict[str, Any]:
        if action not in self._operations:
            raise ToolError(
                "This operation is not available. Please check the available actions.",
                code="action_unavailable",
                status=404,
            )
        return self.__service.call_tool(
            f"{self._app_id}.{action}",
            arguments,
            request_id=request_id,
            source="gui",
        )

    def is_query(self, action: str) -> bool:
        operation = self._operations.get(action)
        return operation is not None and operation.interaction_kind == "query"

    def query(
        self, action: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        operation = self._operations.get(action)
        if operation is None or operation.interaction_kind != "query":
            raise ToolError(
                f"undeclared renderer query: {self._app_id}.{action}",
                code="invalid_view_query",
                status=500,
            )
        return self.__service.read_view(
            f"{self._app_id}.{action}", arguments
        )

    def public_projection(self) -> dict[str, Any]:
        value = self.__service.read_public_view(self._app_id)
        expected = set(self._manifest.interaction.public_collections)
        if set(value) != expected:
            raise ToolError(
                f"invalid renderer projection: {self._app_id}",
                code="invalid_public_projection",
                status=500,
            )
        return value

    def observation(self):
        return self.__service.observe_app(self._app_id)


class WorldMCPService:
    """Exposes all apps of a World as a flat, callable tool registry."""

    def __init__(
        self,
        world: World,
        coordinator: WorldRuntimeCoordinator | None = None,
    ):
        self.world = world
        self.coordinator = coordinator or WorldRuntimeCoordinator(world)
        # Build a name -> (app, method) index once.
        self._tools: dict[str, dict[str, Any]] = {}
        self._index_tools()
        self.adapter = AppServiceAdapter(world, self._tools)

    def _index_tools(self) -> None:
        for app in self.world.apps.values():
            schemas = app.list_tools()
            for schema in schemas:
                self._tools[schema["name"]] = {"schema": schema, "app": app}
            package = getattr(app, "_package_manifest", None)
            if package is None:
                raise RuntimeError(f"App Package was not injected for {app.app_id!r}")
            tools = {schema["name"].split(".", 1)[1] for schema in schemas}
            declared = {row.name for row in package.interaction.operations}
            if tools != declared:
                raise RuntimeError(
                    f"{app.app_id} Product Contract mismatch: "
                    f"missing={sorted(tools - declared)} "
                    f"unknown={sorted(declared - tools)}"
                )
            by_name = {schema["name"].split(".", 1)[1]: schema for schema in schemas}
            for operation in package.interaction.operations:
                input_schema = by_name[operation.name].get("input_schema", {})
                properties = set(input_schema.get("properties", {}))
                required = set(input_schema.get("required", [])) - {"document_handle"}
                mapped = {payload for _product, payload in operation.input_adapter}
                if not mapped.issubset(properties) or not required.issubset(mapped):
                    raise RuntimeError(
                        f"{app.app_id}.{operation.name} Product input mismatch: "
                        f"required_unmapped={sorted(required - mapped)} "
                        f"unknown={sorted(mapped - properties)}"
                    )

    # ---- MCP-facing operations ----

    def list_tools(self) -> list[dict[str, Any]]:
        """Expose the installed features while retaining the full internal contract."""
        return [
            entry["schema"]
            for name, entry in self._tools.items()
            if self._tool_enabled(name, entry)
        ]

    @staticmethod
    def _tool_enabled(name, entry):
        config = getattr(entry["app"], "_organization_binding", {}).get("configuration", {})
        if "module_bindings_json" not in config:
            return True
        action = name.split(".", 1)[1]
        enabled = config.get("enabled_modules")
        return action == "product_modules" or (
            type(enabled) is list and action.split("__", 1)[0] in enabled
        )

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        request_id: str = "",
        source: str = "app-service",
    ) -> dict[str, Any]:
        """Invoke an app command through the versioned service adapter."""
        entry = self._tools.get(name)
        if entry is None:
            raise ToolError(f"unknown tool: {name}", code="not_found", status=404)
        if not self._tool_enabled(name, entry):
            raise ToolError("此账户未开通这项功能。", code="feature_unavailable", status=404)
        app_id, method_name = name.split(".", 1)
        app = entry["app"]
        payload = dict(arguments or {})
        if "document_handle" in payload and source != "gui":
            raise ToolError(
                "unsupported private input", code="invalid_request", status=400
            )
        try:
            update = self.coordinator.execute(
                f"app_command:{name}",
                lambda: self.adapter.execute(
                    AppCommand(
                        app_id=app_id,
                        action=method_name,
                        payload=payload,
                        actor_id=app.current_user or "",
                        request_id=request_id,
                        source=source,
                    )
                ),
            )
        except AppCommandError as exc:
            raise ToolError(
                str(exc), code=exc.code, status=exc.http_status
            ) from exc
        return update.result

    def read_view(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Execute a declared query for rendering without client side effects."""
        if name not in self._tools:
            raise ToolError(
                f"unknown tool: {name}", code="not_found", status=404
            )
        app_id, action = name.split(".", 1)
        try:
            return self.coordinator.read(
                f"app_view:{name}",
                lambda: self.adapter.read_view(app_id, action, arguments),
            )
        except AppCommandError as exc:
            raise ToolError(
                str(exc), code=exc.code, status=exc.http_status
            ) from exc

    def read_public_view(self, app_id: str) -> dict[str, Any]:
        """Read one declared App projection under coordinator read isolation."""
        try:
            return self.coordinator.read(
                f"app_public_view:{app_id}",
                lambda: self.adapter.public_view(app_id),
            )
        except AppCommandError as exc:
            raise ToolError(
                str(exc), code=exc.code, status=exc.http_status
            ) from exc

    def observe_app(self, app_id: str):
        """Read App-owned client activity and notifications consistently."""
        try:
            return self.coordinator.read(
                f"app_observation:{app_id}",
                lambda: self.adapter.observe(app_id),
            )
        except AppCommandError as exc:
            raise ToolError(
                str(exc), code=exc.code, status=exc.http_status
            ) from exc

    def renderer_protocol(self, app_id: str) -> AppRendererProtocol:
        """Bind a renderer to one App's closed Product Contract."""
        return AppRendererProtocol(self, app_id)

    # ---- introspection for CLI/debug ----

    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    def describe(self) -> dict[str, Any]:
        return {
            "apps": sorted(self.world.apps),
            "systems": sorted(self.world.systems),
            "tools": self.tool_names(),
            "world_time": self.world.clock.iso(),
        }
