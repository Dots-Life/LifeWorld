"""Public Python business failures survive App execution and GUI presentation."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from lifeworld.apps.kernel_protocol import AppPermissionProfile
from lifeworld.apps.package_schema import AppRuntimeContext, load_app_package
from lifeworld.apps.platform import AppCommand, AppCommandError
from lifeworld.authoring.schema import AuthoringError
from lifeworld.core.world import World
from lifeworld.gui.renderer import get_renderer
from lifeworld.plugins.runtime import install_plugin
from lifeworld.plugins.scaffold import compile_app_contract
from lifeworld.server.service import WorldMCPService
from worldengine_sdk import Plugin, PluginError

QUOTE_ERROR = "报价已变化或过期，请重新询价后再确认。"
WEATHER_ERROR = "上门区域有严重天气，暂不接受新预约。请待天气恢复后重新询价。"
INTERNAL = "private backend path /engine/private/provider.py and broken credentials"


def object_schema(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


@pytest.fixture
def app_service(tmp_path):
    source = tmp_path / "repair"
    (source / "src").mkdir(parents=True)
    (source / "client").mkdir()
    (source / "src/repair_app.py").write_text(
        """from worldengine_sdk.app import BaseApp, tool

class Application(BaseApp):
    app_id = "repair"
    name = "邻里维修"
    description = "查询报价并预约维修。"

    @tool(description="确认维修预约")
    def book(self, outcome: str):
        return self.ctx.plugins.command("repair-office", "repair.book", {"outcome": outcome})

    @tool(description="查询可约情况")
    def quote(self, outcome: str):
        return self.ctx.plugins.query("repair-office", "repair.quote", {"outcome": outcome})

    @tool(description="读取服务记录")
    def plain_error(self):
        raise ValueError("private backend path /engine/private/provider.py and broken credentials")
"""
    )
    (source / "client/index.html").write_text(
        """<!doctype html><html><body><h1>邻里维修</h1>
{% if product_update %}<p id="reason">{{ product_update.result.error }}</p>
<input name="outcome" value="{{ product_update.form.outcome }}">{% endif %}
</body></html>"""
    )
    (source / "client/icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    operations = [
        {
            "name": name,
            "title": name,
            "kind": kind,
            "input_schema": object_schema(
                {} if name == "plain_error" else {"outcome": {"type": "string"}}
            ),
            "output_schema": object_schema({"status": {"type": "string"}}),
        }
        for name, kind in (
            ("book", "command"),
            ("quote", "query"),
            ("plain_error", "query"),
        )
    ]
    (source / "app_contract.json").write_text(
        json.dumps(
            {
                "app_id": "repair",
                "display_name": "邻里维修",
                "supported_interfaces": ["gui", "cli"],
                "domain": "repair.app",
                "description": "查询报价，确认维修预约。",
                "entrypoint": "repair_app:Application",
                "operations": operations,
                "queries": [],
            }
        )
    )
    compile_app_contract(
        source,
        {
            "package_id": "repair",
            "version": "0.1.0",
            "kind": "app",
            "app_contract": "app_contract.json",
            "app": "app.json",
        },
    )
    package = load_app_package(source)
    world = World(seed=83)
    world.ctx.current_user = "customer:lin"
    world.ctx.current_user_name = "林女士"
    permissions = AppPermissionProfile("repair")
    app = package.load_runtime_class()(AppRuntimeContext(world.ctx, permissions))
    app._package_manifest = package
    app._permission_profile = permissions
    app._organization_binding = {}
    app.set_user(world.ctx.current_user)
    world.register_app(app)
    plugin = Plugin()

    @plugin.command("repair.book")
    def book(ctx, request):
        with ctx.transaction() as tx:
            if request.payload["outcome"] == "stale":
                raise PluginError(
                    "quote_changed", QUOTE_ERROR, details={"private": INTERNAL}
                )
            if request.payload["outcome"] == "crash":
                raise RuntimeError(INTERNAL)
            return tx.finish({"status": "booked"})

    @plugin.view(
        "repair.quote",
        source_name="邻里维修",
        input_schema=object_schema({"outcome": {"type": "string"}}),
        output_schema=object_schema({"status": {"type": "string"}}),
    )
    def quote(ctx, request):
        if request.payload["outcome"] == "weather":
            raise PluginError(
                "service_weather_or_road_unavailable", WEATHER_ERROR, retryable=True
            )
        if request.payload["outcome"] == "crash":
            raise RuntimeError(INTERNAL)
        return {"status": "available"}

    install_plugin(
        world,
        plugin,
        package_id="repair-office",
        binding={"app_id": "repair"},
        operation_permissions=permissions,
    )
    return world, WorldMCPService(world)


def test_plugin_business_command_keeps_reason_and_conflict_status(app_service):
    world, service = app_service
    command = AppCommand(
        "repair",
        "book",
        {"outcome": "stale"},
        world.ctx.current_user,
        request_id="quote-request",
    )
    with pytest.raises(AppCommandError) as captured:
        service.adapter.execute(command)
    assert captured.value.code == "quote_changed"
    assert captured.value.http_status == 409
    assert str(captured.value) == QUOTE_ERROR
    assert INTERNAL not in str(captured.value)
    assert not world.kernel.faulted
    assert world.apps["repair"].get_receipt("quote-request") is None
    assert service.adapter.execute(
        AppCommand("repair", "book", {"outcome": "okay"}, world.ctx.current_user)
    ).result == {"status": "booked"}


def test_plugin_query_weather_reason_survives_read_view(app_service):
    world, service = app_service
    before = world.apps["repair"].client_state
    with pytest.raises(AppCommandError) as captured:
        service.adapter.read_view("repair", "quote", {"outcome": "weather"})
    assert captured.value.code == "service_weather_or_road_unavailable"
    assert captured.value.http_status == 422
    assert str(captured.value) == WEATHER_ERROR
    assert not world.kernel.faulted
    assert world.apps["repair"].client_state == before
    assert service.adapter.read_view("repair", "quote", {"outcome": "okay"}) == {
        "status": "available"
    }


@pytest.mark.parametrize(
    ("action", "outcome", "code", "reason"),
    [
        ("book", "stale", "quote_changed", QUOTE_ERROR),
        ("quote", "weather", "service_weather_or_road_unavailable", WEATHER_ERROR),
    ],
)
def test_real_gui_action_preserves_business_reason_and_form(
    app_service, action, outcome, code, reason
):
    world, service = app_service
    renderer = get_renderer("repair", world.apps["repair"]._package_manifest)(
        world, service
    )
    response = renderer.action(
        action, {"outcome": outcome, "_request_id": "browser-submit"}
    )
    assert response.result == {"error": reason, "error_code": code}
    parameters = {
        key: values[0]
        for key, values in parse_qs(urlsplit(response.redirect).query).items()
    }
    html = renderer.render("index", **parameters)
    assert reason in html
    assert f'value="{outcome}"' in html
    assert INTERNAL not in html
    assert "请检查填写内容后重试" not in html


@pytest.mark.parametrize("action", ["book", "quote"])
def test_plugin_world_fault_hides_internal_exception(app_service, action):
    world, service = app_service
    with pytest.raises(AppCommandError) as captured:
        if action == "book":
            service.adapter.execute(
                AppCommand(
                    "repair", action, {"outcome": "crash"}, world.ctx.current_user
                )
            )
        else:
            service.adapter.read_view("repair", action, {"outcome": "crash"})
    assert world.kernel.faulted
    assert captured.value.code == "service_unavailable"
    assert captured.value.http_status == 503
    assert str(captured.value) == "服务暂时不可用，请稍后重试"
    assert INTERNAL not in str(captured.value)
    # Existing world faults take the same public path on subsequent access.
    with pytest.raises(AppCommandError) as repeated:
        service.adapter.read_view("repair", "quote", {"outcome": "okay"})
    assert repeated.value.http_status == 503
    assert INTERNAL not in str(repeated.value)


def test_unhandled_app_exception_reports_unavailable_without_internal_details(
    app_service,
):
    _world, service = app_service
    with pytest.raises(AppCommandError) as captured:
        service.adapter.read_view("repair", "plain_error")
    assert captured.value.code == "service_unavailable"
    assert captured.value.http_status == 503
    assert str(captured.value) == "服务暂时不可用，请稍后重试"
    assert INTERNAL not in str(captured.value)


def test_authoring_error_remains_internal_contract_failure(app_service, monkeypatch):
    world, service = app_service

    def malformed():
        raise AuthoringError("invalid_output", "/backend/private", INTERNAL)

    monkeypatch.setattr(world.apps["repair"], "plain_error", malformed)
    with pytest.raises(AppCommandError) as captured:
        service.adapter.read_view("repair", "plain_error")
    assert captured.value.code == "invalid_operation_result"
    assert captured.value.http_status == 500
    assert str(captured.value) == "服务数据暂时无法处理，请稍后重试"
    assert INTERNAL not in str(captured.value)
