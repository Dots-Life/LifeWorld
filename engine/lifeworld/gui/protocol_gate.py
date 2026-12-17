"""Static and declared-contract gates for App GUI renderer dependencies."""

from __future__ import annotations

import ast
import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..apps.package_schema import AppPackageManifest, list_installed_packages


_FORBIDDEN_SELF_ATTRIBUTES = {
    "app",
    "ctx",
    "kernel",
    "kernel_port",
    "service",
    "svc",
    "world",
    "_service",
}
_FORBIDDEN_ANY_ATTRIBUTES = {"adapter", "get_app", "get_system", "_kernel"}
_DEPENDENCY_CALLS = {
    "call_tool": "operation",
    "execute": "operation",
    "observe": "observation",
    "observation": "observation",
    "public_collection": "projection",
    "public_projection": "projection_all",
    "public_view": "projection_all",
    "query": "query",
    "read_query": "query",
}


@dataclass(frozen=True)
class RendererProtocolDependency:
    path: str
    class_name: str
    app_id: str
    kind: str
    name: str
    lineno: int


@dataclass(frozen=True)
class RendererProtocolIssue:
    path: str
    lineno: int
    code: str
    detail: str


def _root_name(node: ast.AST) -> str:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _literal_name(call: ast.Call, kind: str) -> str:
    if kind in {"observation", "projection_all"}:
        return "*"
    if not call.args:
        return "<dynamic>"
    value = call.args[0]
    return value.value if isinstance(value, ast.Constant) and isinstance(
        value.value, str
    ) else "<dynamic>"


def _class_app_id(node: ast.ClassDef) -> str:
    for row in node.body:
        if not isinstance(row, (ast.Assign, ast.AnnAssign)):
            continue
        targets = row.targets if isinstance(row, ast.Assign) else [row.target]
        value = row.value
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            continue
        if any(isinstance(target, ast.Name) and target.id == "app_id" for target in targets):
            return value.value
    return ""


class _RendererProtocolVisitor(ast.NodeVisitor):
    def __init__(
        self,
        path: str,
        manifests: dict[str, AppPackageManifest],
    ):
        self.path = path
        self.manifests = manifests
        self.dependencies: list[RendererProtocolDependency] = []
        self.issues: list[RendererProtocolIssue] = []
        self._classes: list[tuple[str, str]] = []

    def _issue(self, node: ast.AST, code: str, detail: str) -> None:
        self.issues.append(
            RendererProtocolIssue(
                self.path,
                int(getattr(node, "lineno", 0)),
                code,
                detail,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._classes.append((node.name, _class_app_id(node)))
        self.generic_visit(node)
        self._classes.pop()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        root = _root_name(node)
        if root == "self" and node.attr in _FORBIDDEN_SELF_ATTRIBUTES:
            self._issue(
                node,
                "private_renderer_handle",
                f"renderer cannot access self.{node.attr}",
            )
        if node.attr in _FORBIDDEN_ANY_ATTRIBUTES:
            self._issue(
                node,
                "privileged_runtime_access",
                f"renderer cannot access .{node.attr}",
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if not isinstance(node.func, ast.Attribute):
            self.generic_visit(node)
            return
        kind = _DEPENDENCY_CALLS.get(node.func.attr)
        if kind is None:
            self.generic_visit(node)
            return
        receiver_root = _root_name(node.func.value)
        if receiver_root != "self":
            self.generic_visit(node)
            return
        class_name, app_id = self._classes[-1] if self._classes else ("", "")
        name = _literal_name(node, kind)
        self.dependencies.append(
            RendererProtocolDependency(
                self.path,
                class_name,
                app_id,
                kind,
                name,
                node.lineno,
            )
        )
        if app_id and name != "<dynamic>":
            self._validate_declared_dependency(node, app_id, kind, name)
        self.generic_visit(node)

    def _validate_declared_dependency(
        self, node: ast.Call, app_id: str, kind: str, name: str
    ) -> None:
        package = self.manifests.get(app_id)
        if package is None:
            self._issue(
                node,
                "unknown_renderer_app",
                f"renderer has no installed Product Contract: {app_id}",
            )
            return
        if kind == "query":
            try:
                operation = package.interaction.operation(name)
            except ValueError:
                self._issue(
                    node,
                    "undeclared_renderer_query",
                    f"query is absent from Product Contract: {app_id}.{name}",
                )
                return
            if operation.interaction_kind != "query":
                self._issue(
                    node,
                    "renderer_read_calls_command",
                    f"renderer read path targets a command: {app_id}.{name}",
                )
        elif kind == "projection" and name not in (
            package.interaction.public_collections
        ):
            self._issue(
                node,
                "undeclared_public_projection",
                f"collection is absent from Product Contract: {app_id}.{name}",
            )
        elif kind == "operation":
            action = name.split(".", 1)[-1]
            if name.count(".") == 1 and not name.startswith(f"{app_id}."):
                self._issue(
                    node,
                    "cross_app_renderer_operation",
                    f"renderer operation crosses App boundary: {app_id} -> {name}",
                )
                return
            try:
                package.interaction.operation(action)
            except ValueError:
                self._issue(
                    node,
                    "undeclared_renderer_operation",
                    f"operation is absent from Product Contract: {app_id}.{action}",
                )


def audit_renderer_source(
    source: str,
    *,
    path: str = "<renderer>",
    manifests: dict[str, AppPackageManifest] | None = None,
) -> tuple[tuple[RendererProtocolDependency, ...], tuple[RendererProtocolIssue, ...]]:
    """Enumerate dependencies and violations in one renderer source file."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        issue = RendererProtocolIssue(
            path,
            int(exc.lineno or 0),
            "invalid_renderer_source",
            str(exc),
        )
        return (), (issue,)
    visitor = _RendererProtocolVisitor(path, manifests or list_installed_packages())
    visitor.visit(tree)
    return tuple(visitor.dependencies), tuple(visitor.issues)


def audit_renderer_sources(
    gui_root: str | Path | None = None,
) -> tuple[tuple[RendererProtocolDependency, ...], tuple[RendererProtocolIssue, ...]]:
    """Audit every maintained renderer module and enumerate its dependencies."""
    root = Path(gui_root) if gui_root is not None else Path(__file__).resolve().parent
    paths = [
        root / "renderer.py",
        root / "business_renderer.py",
        root / "declarative_renderer.py",
        *sorted((root / "renderers").glob("*.py")),
    ]
    manifests = list_installed_packages()
    dependencies: list[RendererProtocolDependency] = []
    issues: list[RendererProtocolIssue] = []
    for path in paths:
        if not path.is_file():
            continue
        file_dependencies, file_issues = audit_renderer_source(
            path.read_text(encoding="utf-8"),
            path=str(path),
            manifests=manifests,
        )
        dependencies.extend(file_dependencies)
        issues.extend(file_issues)
    return tuple(dependencies), tuple(issues)


def audit_registered_renderer_contracts() -> tuple[RendererProtocolIssue, ...]:
    """Align surfaces and projection owners with every Built-in contract."""
    from .renderer import get_renderer

    # Import for registration side effects before looking up renderer classes.
    from . import renderers as _renderers  # noqa: F401

    issues: list[RendererProtocolIssue] = []
    for app_id, package in list_installed_packages().items():
        renderer = get_renderer(app_id)
        if renderer is None:
            issues.append(
                RendererProtocolIssue(
                    package.runtime.entrypoint,
                    0,
                    "missing_builtin_renderer",
                    f"Built-in App has no renderer: {app_id}",
                )
            )
            continue
        sections = tuple(getattr(renderer, "sections", ()))
        actions = [action for section in sections for action in section.actions]
        declared = [operation.name for operation in package.interaction.operations]
        if len(actions) != len(set(actions)) or set(actions) != set(declared):
            issues.append(
                RendererProtocolIssue(
                    f"renderer:{renderer.__name__}",
                    0,
                    "surface_operation_mismatch",
                    f"{app_id}: actions={sorted(actions)} declared={sorted(declared)}",
                )
            )
        catalogs = {
            collection for section in sections for collection in section.catalog_fields
        }
        unknown_catalogs = catalogs - set(package.interaction.public_collections)
        if unknown_catalogs:
            issues.append(
                RendererProtocolIssue(
                    f"renderer:{renderer.__name__}",
                    0,
                    "surface_projection_mismatch",
                    f"{app_id}: undeclared catalogs={sorted(unknown_catalogs)}",
                )
            )

        module_name, class_name = package.runtime.entrypoint.split(":", 1)
        app_class = getattr(importlib.import_module(module_name), class_name)
        owners: dict[str, Any] = getattr(app_class, "PUBLIC_PROJECTION_OWNERS", {})
        if set(owners) != set(package.interaction.public_collections):
            issues.append(
                RendererProtocolIssue(
                    package.runtime.entrypoint,
                    0,
                    "projection_owner_mismatch",
                    f"{app_id}: owners={sorted(owners)} declared="
                    f"{sorted(package.interaction.public_collections)}",
                )
            )
        kinds = {
            operation.name: operation.interaction_kind
            for operation in package.interaction.operations
        }
        command_owners = sorted(
            source_name
            for source in owners.values()
            for source_name in [source if isinstance(source, str) else source[0]]
            if kinds.get(source_name) not in {None, "query"}
        )
        if command_owners:
            issues.append(
                RendererProtocolIssue(
                    package.runtime.entrypoint,
                    0,
                    "command_projection_owner",
                    f"{app_id}: public projections call commands={command_owners}",
                )
            )
    return tuple(issues)
