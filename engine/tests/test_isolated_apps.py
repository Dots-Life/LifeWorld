"""Application and template code must use the same enforced process boundary."""

from pathlib import Path
import json

import pytest

from lifeworld.apps.package_schema import load_app_package
from lifeworld.apps.platform import AppCommandError
from lifeworld.package_runtime.source import (
    IsolatedRuntime,
    IsolatedSource,
    PackageExecutionError,
)
from lifeworld.server.service import WorldMCPService

pytest_plugins = ("tests.test_plugin_app_errors",)


def replace_app(world, transform):
    previous = world.apps["repair"]
    root = previous._package_manifest.package_root
    code = root / "src/repair_app.py"
    code.write_text(transform(code.read_text()))
    package = load_app_package(root)
    app = package.load_runtime_class()(previous.ctx)
    app._package_manifest = package
    app._permission_profile = previous._permission_profile
    app._organization_binding = previous._organization_binding
    app.set_user(previous.current_user)
    world.register_app(app)
    return WorldMCPService(world)


def test_app_import_and_method_cannot_read_host_environment(app_service, monkeypatch):
    world, _ = app_service
    monkeypatch.setenv("LIFEWORLD_PRIVATE_PROBE", "sensitive")
    service = replace_app(
        world,
        lambda code: (
            'import os\nassert os.getuid() == 65534\nassert "LIFEWORLD_PRIVATE_PROBE" not in os.environ\n'
            + code.replace(
                'raise ValueError("private backend path /engine/private/provider.py and broken credentials")',
                'return {"status": str(os.getuid())}',
            )
        ),
    )
    result = service.adapter.read_view("repair", "plain_error")
    assert result["status"] == "65534"
    assert world.kernel.status == "RUNNING"


def test_app_query_cannot_submit_a_business_command(app_service):
    world, _ = app_service
    service = replace_app(
        world,
        lambda code: code.replace(
            'return self.ctx.plugins.query("repair-office", "repair.quote", {"outcome": outcome})',
            'return self.ctx.plugins.command("repair-office", "repair.book", {"outcome": outcome})',
        ),
    )
    before = world.get_system("plugins").snapshot()
    with pytest.raises(AppCommandError) as caught:
        service.adapter.read_view("repair", "quote", {"outcome": "okay"})
    assert caught.value.code == "read_only"
    assert world.get_system("plugins").snapshot() == before
    assert world.kernel.status == "RUNNING"


def test_isolated_uuid_imports_share_the_opening_scope_without_changing_host_uuid(
    app_service,
):
    import uuid
    from lifeworld.core.identifiers import identifier_scope

    world, _ = app_service
    host_uuid4 = uuid.uuid4
    service = replace_app(
        world,
        lambda code: (
            "from uuid import uuid4\nimport importlib\n"
            + code.replace(
                'raise ValueError("private backend path /engine/private/provider.py and broken credentials")',
                'return {"status": str(uuid4()) + ":" + str(importlib.import_module("uuid").uuid4())}',
            )
        ),
    )

    def read():
        return service.adapter.read_view("repair", "plain_error")["status"]

    with identifier_scope("same-opening"):
        first = [read(), read()]
    with identifier_scope("same-opening"):
        repeated = [read(), read()]
    assert first == repeated and first[0] != first[1]
    assert all(
        uuid.UUID(part).version == 4 for result in first for part in result.split(":")
    )
    assert read() != read()
    assert uuid.uuid4 is host_uuid4


def test_app_failure_restores_without_faulting_the_world(app_service):
    world, service = app_service
    with pytest.raises(AppCommandError) as caught:
        service.adapter.read_view("repair", "plain_error")
    assert caught.value.http_status == 503
    saved = world.snapshot()
    incident = world.apps["repair"]._failure["incident_id"]
    world.restore(saved)
    assert world.kernel.status == "RUNNING"
    assert world.apps["repair"]._failure["incident_id"] == incident
    with pytest.raises(AppCommandError) as repeated:
        service.adapter.public_view("repair")
    assert repeated.value.http_status == 503


def test_product_restore_and_snapshot_do_not_replace_runtime_lifecycle(app_service):
    """Real isolated worker + World persistence, with normal product names."""
    from lifeworld.plugins.scaffold import compile_app_contract

    world, _ = app_service
    previous = world.apps["repair"]
    root = previous._package_manifest.package_root
    code = root / "src/repair_app.py"
    code.write_text(
        code.read_text()
        + """

    @tool(description="恢复回收站文件")
    def restore(self, file_id: str):
        self.file_id = file_id
        self.file_restores = getattr(self, "file_restores", 0) + 1
        return {"status": "restored:" + file_id}

    @tool(description="查看文件快照")
    def snapshot(self):
        return {"status": "file:" + getattr(self, "file_id", "none")}
"""
    )
    contract = json.loads((root / "app_contract.json").read_text())
    for name, kind, fields in [
        ("restore", "command", {"file_id": {"type": "string"}}),
        ("snapshot", "query", {}),
    ]:
        contract["operations"].append(
            dict(
                name=name,
                title=name,
                kind=kind,
                input_schema=dict(
                    type="object",
                    properties=fields,
                    required=list(fields),
                    additionalProperties=False,
                ),
                output_schema=dict(
                    type="object",
                    properties={"status": {"type": "string"}},
                    required=["status"],
                    additionalProperties=False,
                ),
            )
        )
    (root / "app_contract.json").write_text(json.dumps(contract))
    compile_app_contract(
        root,
        dict(
            package_id="repair",
            version="0.1.0",
            kind="app",
            app_contract="app_contract.json",
            app="app.json",
        ),
    )
    package = load_app_package(root)
    app = package.load_runtime_class()(previous.ctx)
    app._package_manifest = package
    app._permission_profile = previous._permission_profile
    app._organization_binding = previous._organization_binding
    app.set_user(previous.current_user)
    world.register_app(app)
    service = WorldMCPService(world)

    assert service.call_tool("repair.snapshot", {}) == {"status": "file:none"}
    assert service.call_tool(
        "repair.restore", {"file_id": "receipt-1"}, request_id="restore-1"
    ) == {"status": "restored:receipt-1"}
    saved = world.snapshot()
    assert saved["apps"]["repair"]["owned"]["file_restores"] == 1
    assert service.call_tool(
        "repair.restore", {"file_id": "receipt-2"}, request_id="restore-2"
    ) == {"status": "restored:receipt-2"}
    assert service.call_tool("repair.snapshot", {}) == {"status": "file:receipt-2"}

    world.restore(saved)
    assert world.kernel.status == "RUNNING"
    assert service.call_tool("repair.snapshot", {}) == {"status": "file:receipt-1"}
    assert world.snapshot()["apps"]["repair"]["owned"]["file_restores"] == 1
    # A normal second restore is still a business command, rather than a
    # lifecycle route accidentally accepting a public file identifier.
    assert service.call_tool(
        "repair.restore", {"file_id": "receipt-3"}, request_id="restore-3"
    ) == {"status": "restored:receipt-3"}
    assert world.snapshot()["apps"]["repair"]["owned"]["file_restores"] == 2
    assert not any(
        name.rsplit(".", 1)[-1].startswith("_") for name in service.tool_names()
    )


def test_component_failure_is_a_durable_change_even_without_a_business_commit(
    app_service, tmp_path
):
    from lifeworld.core.world_state_store import WorldStateStore

    world, service = app_service
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    position = world.kernel.event_store.position
    with pytest.raises(AppCommandError):
        service.adapter.read_view("repair", "plain_error")
    assert world.kernel.event_store.position == position
    assert store.needs_semantic_save(world)
    store.save(world)
    assert not store.needs_semantic_save(world)
    store.close()
    restored, saved = WorldStateStore.open(tmp_path / "state")
    assert saved["apps"]["repair"]["failure"] == world.apps["repair"]._failure
    restored.close()


def test_recovery_keeps_failure_history_in_health_and_durable_state(
    app_service, tmp_path, monkeypatch
):
    from copy import deepcopy
    from unittest.mock import Mock
    from types import SimpleNamespace
    from lifeworld.server import http_api
    from lifeworld.core.world_state_store import WorldStateStore
    from lifeworld.kernel.component_faults import component_health

    world, service = app_service
    store = WorldStateStore.create(tmp_path / "state", world.snapshot())
    with pytest.raises(AppCommandError):
        service.adapter.read_view("repair", "plain_error")
    app = world.apps["repair"]
    app.retry_failed_execution(app._failure["incident_id"])
    assert app.public_view() is not None
    assert store.needs_semantic_save(world)
    health = component_health(world)
    assert health["failure_count"] == 1 and health["active_count"] == 0
    store.save(world)
    assert not store.needs_semantic_save(world)
    saved = world.snapshot()
    world.restore(saved)
    assert component_health(world) == health
    broken = deepcopy(saved["apps"]["repair"])
    broken["failure_history"][0]["recovered_at_sec"] = None
    with pytest.raises(ValueError, match="differs from its history"):
        app._restore_runtime(broken)
    app._restore_runtime(saved["apps"]["repair"])
    state = SimpleNamespace(world=world)
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path, handler._json = "/runtime-health", Mock()
    handler.do_GET()
    assert handler._json.call_args.args[0]["ok"] is False
    assert handler._json.call_args.args[0]["components"] == health
    store.close()


def test_unrestricted_jinja_python_access_stays_inside_renderer_process(
    tmp_path, monkeypatch
):
    # Even an expression that can reach Python objects inside Jinja cannot
    # cross the process filesystem/network boundary.
    root = tmp_path / "renderer"
    (root / "src").mkdir(parents=True)
    (root / "client").mkdir()
    (
        root / "src/example.py"
    ).write_text("""from worldengine_sdk.gui import BusinessRenderer
class Renderer(BusinessRenderer):
    app_id = "test"
    pages = {"index":"index.html"}
    def render_index(self, **params):
        return {}
""")
    secret = tmp_path / "private-file"
    secret.write_text("must not escape")
    monkeypatch.setenv("LIFEWORLD_PRIVATE_PROBE", "sensitive")
    client = root / "client/index.html"
    client.write_text(
        '{{ cycler.__init__.__globals__.os.getenv("LIFEWORLD_PRIVATE_PROBE") }}'
    )
    request = {
        "action": "renderer.invoke",
        "method": "render",
        "args": ["index"],
        "kwargs": {},
        "app_id": "test",
        "timezone": "Asia/Shanghai",
        "state": {},
        "product": None,
        "package": {
            "collections": [],
            "operations": [],
            "ui": {},
            "display_name": "Test",
            "category": "utility",
            "public": {},
        },
    }

    def dispatch(name, args, kwargs):
        assert name == "observation" and not args and not kwargs
        return {"current_user": "user", "current_user_name": "User"}

    runtime = IsolatedSource(root, "example:Renderer", client_root=root / "client")
    assert runtime.execute(request, dispatch)["value"] == "None"
    client.write_text(
        "{{ cycler.__init__.__globals__.__builtins__.open("
        + repr(str(secret))
        + ").read() }}"
    )
    runtime = IsolatedSource(root, "example:Renderer", client_root=root / "client")
    with pytest.raises(PackageExecutionError):
        runtime.execute(request, dispatch)
    assert secret.read_text() == "must not escape"


def test_sdk_application_primitives_have_no_engine_import(tmp_path):
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            'import sys; from worldengine_sdk.app import BaseApp, KernelIntent; from worldengine_sdk.gui import BusinessRenderer; assert not any(n == "lifeworld" or n.startswith("lifeworld.") for n in sys.modules)',
        ],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_declarative_template_without_python_sources_is_isolated(tmp_path):
    client = tmp_path / "client"
    client.mkdir()
    (client / "index.html").write_text(
        "{{ current_user }} {{ stamp | local_datetime }} {{ operations.book.title }}"
    )
    runtime = IsolatedRuntime(client_root=client)
    request = {
        "action": "template.render",
        "template": "index.html",
        "timezone": "Asia/Shanghai",
        "context": {
            "current_user": "<林>",
            "stamp": "2026-09-29T01:00:00+00:00",
            "operations": {"book": {"title": "预约"}},
        },
    }
    assert runtime.execute(request) == "&lt;林&gt; 2026-09-29 09:00 预约"
    # Paths outside the package never become templates, including absolute ones.
    private = tmp_path / "secret.html"
    private.write_text("private")
    with pytest.raises(PackageExecutionError):
        runtime.execute({**request, "template": str(private)})
    (client / "index.html").write_text("{{ cycler.__init__.__globals__.os.environ }}")
    runtime = IsolatedRuntime(client_root=client)
    with pytest.raises(PackageExecutionError):
        runtime.execute(request)
