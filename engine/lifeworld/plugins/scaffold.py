"""Generate canonical App metadata from ordinary public Python API descriptions."""

from __future__ import annotations
import json
from pathlib import Path
from lifeworld.core.events import ENGINE_VERSION
from .packaging import PackageBuildError, write_json


EMPTY = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


def compile_app_contract(root: Path, project: dict) -> None:
    path = (root / project["app_contract"]).resolve()
    if root.resolve() not in path.parents:
        raise PackageBuildError("app_contract must be inside the project")
    contract = json.loads(path.read_text())
    required = {
        "display_name",
        "domain",
        "description",
        "entrypoint",
        "operations",
        "queries",
        "supported_interfaces",
    }
    allowed = required | {
        "app_id",
        "category",
        "operating_model",
        "system_capabilities",
        "configuration_schema",
        "service_requirements",
        "assets",
        "pages",
        "client",
        "protection",
    }
    if (
        not isinstance(contract, dict)
        or not required <= set(contract)
        or set(contract) - allowed
    ):
        raise PackageBuildError(
            "app_contract requires display_name, domain, description, entrypoint, operations, queries and supported_interfaces"
        )
    from lifeworld.task_package.runtime_capabilities import validate_app_interfaces

    try:
        interfaces = validate_app_interfaces(
            contract["supported_interfaces"], label="app_contract.supported_interfaces"
        )
    except ValueError as error:
        raise PackageBuildError(
            f"app_contract.supported_interfaces: {error}"
        ) from error
    from lifeworld.apps.package_schema import AppPackageError, site_protection_tier

    try:
        protection = site_protection_tier(
            contract.get("protection"), label="app_contract"
        )
    except AppPackageError as error:
        raise PackageBuildError(str(error)) from error
    client_options = contract.get("client", {})
    if type(client_options) is not dict or set(client_options) - {
        "mode",
        "root",
        "entrypoint",
        "icon",
        "delivery_variants",
        "website_enabled",
    }:
        raise PackageBuildError(
            "client accepts mode, root, entrypoint, icon and delivery_variants"
        )
    client_mode = client_options.get("mode", "renderer")
    if client_mode not in {"static", "renderer"}:
        raise PackageBuildError("client.mode must be static or renderer")
    if client_mode == "static" and (contract.get("pages") or contract["queries"]):
        raise PackageBuildError("static clients execute their own queries and routes")
    app_id = contract.get("app_id")
    if not isinstance(app_id, str) or not app_id:
        raise PackageBuildError("app_contract requires its explicit executable app_id")
    pages = {
        "index": {
            "template": "index.html",
            "parameter_schema": EMPTY,
            "queries": contract["queries"],
        }
    }
    additional_pages = contract.get("pages", {})
    if not isinstance(additional_pages, dict):
        raise PackageBuildError(
            "app_contract pages must map page names to template, parameter_schema and queries"
        )
    pages.update(additional_pages)
    operations = []
    query_names = []
    command_names = []
    for declaration in contract["operations"]:
        if not isinstance(declaration, dict) or set(declaration) - {
            "name",
            "kind",
            "title",
            "input_schema",
            "output_schema",
            "labels",
        }:
            raise PackageBuildError(
                "Each operation declares name, kind, title, input_schema, output_schema and optional labels"
            )
        name, kind = declaration["name"], declaration["kind"]
        if kind not in {"query", "command"}:
            raise PackageBuildError(f"{name}: kind must be query or command")
        inputs, output = declaration["input_schema"], declaration["output_schema"]
        labels = declaration.get("labels", {})
        fields = {}
        for field, schema in inputs["properties"].items():
            fields[field] = {
                "control": "checkbox"
                if schema["type"] == "boolean"
                else "number"
                if schema["type"] in {"integer", "number"}
                else "textarea"
                if field in {"content", "notes"}
                else "text",
                "label": labels.get(field, field),
                "placeholder": "",
                "help": "",
                "multiple": False,
                "options": [],
                "source": {"kind": "none"},
            }
        operations.append(
            {
                "name": name,
                "interaction_kind": kind,
                "screen_id": "main",
                "success_transition": "stay" if kind == "query" else "detail",
                "view_model": list(output["properties"])
                + [
                    key
                    for key in ("error", "error_code")
                    if key not in output["properties"]
                ],
                "input_adapter": {key: key for key in inputs["properties"]},
                "loading_policy": "inline" if kind == "query" else "button",
                "idempotency_policy": "query" if kind == "query" else "request_id",
                "error_mapping": {
                    "field_validation": "inline",
                    "business_rejected": "banner",
                    "conflict": "conflict",
                    "not_found": "not_found",
                    "permission_denied": "login",
                    "service_unavailable": "unavailable",
                },
                "input_schema": inputs,
                "ui": {
                    "fields": fields,
                    "result": {
                        "layout": "card",
                        "title": declaration["title"],
                        "empty_text": "当前没有相关记录",
                    },
                    "refresh": {"mode": "manual", "while_statuses": []},
                },
            }
        )
        (query_names if kind == "query" else command_names).append(name)
    phases = (
        "discovery",
        "detail",
        "selection",
        "confirmation",
        "status",
        "notification",
        "cancellation",
        "recovery",
    )
    journey = {phase: [] for phase in phases}
    journey["discovery"], journey["confirmation"] = query_names, command_names
    exemptions = {
        "discovery": "首页直接展示服务说明，查询功能将在作者提供查询接口后加入。",
        "detail": "当前记录在首页查询结果中完整展示，尚未提供另外的详情视图。",
        "selection": "用户直接填写此次操作的信息，服务端按提交时的当前状态校验。",
        "confirmation": "当前版本提供查询接口，尚未提供会建立履约承诺的提交接口。",
        "status": "用户重新执行首页查询即可查看记录的当前状态。",
        "notification": "当前版本通过刷新服务记录查看变化，尚未提供主动消息订阅。",
        "cancellation": "当前版本未声明取消接口，后续业务若支持撤销应由作者加入相应操作。",
        "recovery": "操作失败后保留当前输入，用户可修改信息并再次提交。",
    }
    from lifeworld.authoring.contracts import capability

    for index, name in enumerate(contract.get("system_capabilities", [])):
        try:
            capability(name)
        except ValueError as error:
            raise PackageBuildError(
                f"app_contract.json/system_capabilities/{index}: {name!r} has no public system contract. "
                "If this is an organization service, declare service_requirements and the provider's "
                "service_exports, then bind the exact instance in Task binding.service_bindings and "
                "grants.kernel with plugin:<instance>. Do not list organization services as system_capabilities."
            ) from error
    requested = [
        {"capability": name, "resources": ["*"]}
        for name in contract.get("system_capabilities", [])
    ]
    from .service_contracts import service_contracts

    try:
        services = service_contracts(
            contract.get("service_requirements", {}), requirements=True
        )
    except ValueError as exc:
        raise PackageBuildError(f"invalid service_requirements: {exc}") from exc
    requested.extend(
        {"capability": name, "resources": ["plugin:*"]}
        for name in sorted({row["operation"] for row in services.values()})
    )
    # An App's embedded Python backend is part of the same permission request.
    # Reuse its explicit declarations instead of inventing another implicit grant.
    from .operation_authority import validate_operation_binding, bound_grant
    from dataclasses import asdict

    binding = project.get("binding", {})
    validate_operation_binding(binding)
    backend_services = service_contracts(project.get("service_requirements", {}), requirements=True)
    backend_kinds = {spec["operation"]: spec["kind"] for spec in backend_services.values()}
    for name in binding.get("resources", {}):
        try:
            kind = capability(name).kind
        except ValueError:
            kind = backend_kinds.get(name)
            if kind is None:
                continue
        # A bundled backend's bank or supplier dependency contributes to its
        # permission ceiling without turning that dependency into a frontend
        # interface. PluginPort still requires the App's own service contract
        # before it permits a direct call to another organization's backend.
        if not any(row["capability"] == name for row in requested):
            requested.append(asdict(bound_grant(binding, name, kind)))
    for name in backend_kinds:
        if not any(row["capability"] == name for row in requested):
            # Templated backend installations select their actual suppliers
            # in Task bindings. This is the software's maximum request; the
            # installed grant and both service bindings still select a target.
            requested.append({"capability": name, "resources": ["plugin:*"]})
    app = {
        "schema_id": "lifeworld.app-package",
        "app_kernel_protocol_id": "lifeworld.app-kernel",
        "app_id": app_id,
        "display_name": contract["display_name"],
        "version": project["version"],
        "category": contract.get("category", "生活服务"),
        "domain": contract["domain"],
        "operating_model": contract.get("operating_model", "local_personal"),
        "runtime": {"kind": "python", "entrypoint": contract["entrypoint"]},
        "client": {
            "root": client_options.get("root", "client"),
            "entrypoint": client_options.get("entrypoint", pages["index"]["template"]),
            "icon": client_options.get("icon", "icon.svg"),
            "mode": client_mode,
            "assets": contract.get("assets", []),
            **(
                {"website_enabled": client_options["website_enabled"]}
                if "website_enabled" in client_options
                else {}
            ),
            **(
                {"delivery_variants": client_options["delivery_variants"]}
                if "delivery_variants" in client_options
                else {}
            ),
        },
        "supported_interfaces": list(interfaces),
        "requested_permissions": {
            "kernel": requested,
            "peers": [],
        },
        "actions": [],
        "actor_policies": [],
        "interaction": {
            "screens": ["main"],
            "operations": operations,
            "public_collections": [],
        },
        "configuration_schema": contract.get("configuration_schema", EMPTY),
        "service_requirements": contract.get("service_requirements", {}),
        "product_contract": {
            "mental_model": contract["description"],
            "entry_screen": "main",
            "navigation": {"main": "首页"},
            "journey": journey,
            "phase_exemptions": {
                key: exemptions[key] for key in phases if not journey[key]
            },
            "notification": "刷新服务记录可以查看最新状态。",
            "error_recovery": "操作失败后保留输入，修改信息后可重试。",
            "presentation_bindings": [],
            "selection_bindings": [],
        },
        "ui": {"pages": pages}
        if client_mode == "renderer" and client_options.get("website_enabled", True)
        else {},
    }
    # Absent stays absent: the generated app.json of an undeclared App is
    # byte-identical to earlier compilers (default tier "none").
    if "protection" in contract:
        app["protection"] = protection
    write_json(root / project["app"], app)


PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{{ app_name }}</title>{% include 'ui/style.html' %}</head><body><header><strong>{{ app_name }}</strong><span>个人服务</span></header><main>{% from 'ui/forms.html' import fields %}
{% if product_update %}<section aria-live="polite"><h2>操作结果</h2><pre>{{ product_update.result | tojson(indent=2) }}</pre></section>{% endif %}
{% for name, view in views.items() %}<section><h2>服务记录</h2><pre>{{ view.result | tojson(indent=2) }}</pre></section>{% endfor %}
{% for name, operation in operations.items() %}<section><h2>{{ operation.ui.result.title }}</h2><form method="post" action="/gui/{{ app_id }}/{{ name }}">{{ fields(operation) }}<button>{{ operation.ui.result.title }}</button></form></section>{% endfor %}</main></body></html>"""


def init_package(
    package_id: str,
    output: Path,
    *,
    command: str,
    name: str = "",
    version: str = "0.1.0",
) -> dict:
    if output.exists():
        raise PackageBuildError("init output already exists")
    from lifeworld.core.package_identity import valid_package_id
    import re

    if not valid_package_id(package_id):
        raise PackageBuildError("package_id must be an ASCII software ID")
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", command):
        raise PackageBuildError(
            "command must be an English CLI/implementation identifier"
        )
    name = name or package_id
    module = "we_" + command.replace("-", "_")
    source = output / "src" / module
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("")
    (source / "app.py").write_text(f"""from worldengine_sdk.app import BaseApp, tool

class Application(BaseApp):
    app_id = {command!r}
    name = {name!r}
    description = "个人笔记服务"
    @tool(description="查看笔记")
    def list_notes(self):
        return self.ctx.plugins.query(self.ctx.backend_instance, {command + ".notes.read"!r}, {{}})
    @tool(description="保存笔记")
    def save_note(self, title: str, content: str):
        return self.ctx.plugins.command(self.ctx.backend_instance, {command + ".note.save"!r}, {{"title": title, "content": content}})
""")
    (source / "plugin.py").write_text(f"""from worldengine_sdk import Plugin

ROW = {{"type": "object", "properties": {{"note_id": {{"type": "string"}}, "title": {{"type": "string"}}, "content": {{"type": "string"}}, "owner": {{"type": "string"}}}}, "required": ["note_id", "title", "content", "owner"], "additionalProperties": False}}

def create_plugin():
    plugin = Plugin().record("notes", ROW)
    @plugin.command({command + ".note.save"!r})
    def save(ctx, request):
        with ctx.transaction() as tx:
            note_id = ctx.new_id("note")
            tx.records.insert("notes", note_id, {{"note_id": note_id, "title": request.payload["title"], "content": request.payload["content"], "owner": ctx.actor_id}})
            return tx.finish({{"note_id": note_id, "status": "saved"}})
    @plugin.view({command + ".notes.read"!r}, source_name={name!r}, output_schema={{
        "type": "object", "properties": {{"notes": {{"type": "array", "items": {{
            "type": "object", "properties": {{key: value for key, value in ROW["properties"].items() if key != "owner"}},
            "required": ["note_id", "title", "content"], "additionalProperties": False
        }}}}}}, "required": ["notes"], "additionalProperties": False
    }})
    def read(ctx, request):
        return {{"notes": [{{key: value for key, value in row.data.items() if key != "owner"}} for row in ctx.records.list("notes") if row.data["owner"] == ctx.actor_id]}}
    return plugin
""")
    string = {"type": "string"}
    contract = {
        "supported_interfaces": ["gui", "cli"],
        "display_name": name,
        "app_id": command,
        "domain": command.replace("_", "-") + ".app",
        "description": "保存个人笔记，查看已保存的标题与正文。",
        "entrypoint": module + ".app:Application",
        "operations": [
            {
                "name": "list_notes",
                "title": "查看笔记",
                "kind": "query",
                "input_schema": EMPTY,
                "output_schema": {
                    "type": "object",
                    "properties": {
                        "notes": {"type": "array", "items": {"type": "object"}}
                    },
                    "required": ["notes"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "save_note",
                "title": "保存笔记",
                "kind": "command",
                "input_schema": {
                    "type": "object",
                    "properties": {"title": string, "content": string},
                    "required": ["title", "content"],
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "properties": {"note_id": string, "status": string},
                    "required": ["note_id", "status"],
                    "additionalProperties": False,
                },
                "labels": {"title": "标题", "content": "正文"},
            },
        ],
        "queries": [{"id": "notes", "operation": "list_notes", "arguments": {}}],
    }
    write_json(output / "app_contract.json", contract)
    write_json(
        output / "worldengine.json",
        {
            "schema_id": "lifeworld.python-package",
            "engine_version": ENGINE_VERSION,
            "package_id": package_id,
            "release_id": package_id + "-v" + version,
            "display_name": name,
            "version": version,
            "kind": "app",
            "app": "app.json",
            "app_contract": "app_contract.json",
            "entrypoint": module + ".plugin:create_plugin",
        },
    )
    (output / "pyproject.toml").write_text(
        f'[build-system]\nrequires = ["setuptools>=65", "wheel"]\nbuild-backend = "setuptools.build_meta"\n\n[project]\nname = "worldengine-{command.replace("_", "-")}"\nversion = "{version}"\nrequires-python = ">=3.11"\ndependencies = []\n\n[tool.setuptools.packages.find]\nwhere = ["src"]\n'
    )
    (output / "client").mkdir()
    (output / "client/index.html").write_text(PAGE)
    (output / "client/icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="12" fill="#196e60"/><path d="M18 18h28v28H18z" fill="white"/></svg>'
    )
    (output / "SUBMISSION.md").write_text(
        "# 首次提交\n\n提供个人笔记的保存和查询，前端与接口。请通过独立 Task 验证业务。\n"
    )
    return {
        "package_id": package_id,
        "package_version": version,
        "source_dir": str(output.resolve()),
    }
