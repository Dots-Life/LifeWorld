"""Render client assets supplied by a declarative App Package."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ..authoring.frontend import coerce_value, page_context
from ..apps.package_schema import AppPackageManifest
from ..package_runtime.source import IsolatedRuntime
from ..package_runtime.renderer_failures import renderer_execution
from .renderer import BaseRenderer
from .surface import ActionOutcome


class DeclarativePackageRenderer:
    """Thin GUI adapter; all mutations still pass through WorldMCPService."""

    def __init__(self, world, service, package: AppPackageManifest):
        self._timezone = world.clock.timezone
        self._failures = world.renderer_failures
        del world
        self.package = package
        self.manifest = package
        self.app_id = package.app_id
        self._protocol = service.renderer_protocol(package.app_id)
        if self._protocol.manifest.content_digest != package.content_digest:
            raise ValueError(f"declarative renderer package mismatch: {package.app_id}")
        self._view_results: dict[str, dict[str, Any]] = {}
        self._runtime = IsolatedRuntime(client_root=package.client_root())

    def _render_template(self, template: str, context: dict[str, Any]) -> str:
        return self._runtime.execute(
            {
                "action": "template.render",
                "template": template,
                "timezone": str(self._timezone),
                "context": context,
            }
        )

    @renderer_execution
    def render(self, page: str, **params: Any) -> str:
        template, views = page_context(self.package, page, params, self._protocol)
        update = self._view_results.pop(str(params.get("view_result", "")), None)
        observation = self._protocol.observation()
        rendered = self._render_template(
            template,
            dict(
                app_id=self.app_id,
                app_name=self.package.display_name,
                timezone=str(self._timezone),
                current_user=observation.current_user,
                collections=self._protocol.public_projection(),
                params=params,
                product_update=update,
                views=views,
                operations={
                    row.name: asdict(row) for row in self.package.interaction.operations
                },
                assets={
                    name: f"/gui/assets/apps/{self.app_id}/{name}"
                    for name in self.package.client.assets
                },
            ),
        )
        rendered = BaseRenderer._inject_product_update(rendered, update)
        return (
            BaseRenderer._inject_product_behaviors(rendered)
            if self.package.ui.get("form_helpers", False)
            else rendered
        )

    @renderer_execution
    def action(self, method: str, form: dict[str, Any]) -> ActionOutcome:
        schema = self._protocol.operation_schemas().get(method)
        if schema is None:
            return ActionOutcome({"error": "该功能暂时不可用"})
        operation = self.package.interaction.operation(method)
        request_id = str(form.get("_request_id", "")) or __import__("uuid").uuid4().hex
        from ..server.service import ToolError

        try:
            payload = self._coerce(
                schema["input_schema"], form, operation.input_adapter, operation.ui["fields"]
            )
            from datetime import datetime

            for key, spec in operation.ui["fields"].items():
                if spec["control"] == "datetime_local" and key in payload:
                    moment = datetime.fromisoformat(payload[key])
                    if moment.tzinfo is None:
                        moment = moment.replace(tzinfo=self._timezone)
                    payload[key] = moment.isoformat()
            result = self._protocol.execute(method, payload, request_id=request_id)
        except ValueError as exc:
            result = {"error": str(exc), "error_code": "field_validation"}
        except ToolError as exc:
            if exc.status >= 500:
                raise
            result = {"error": str(exc), "error_code": exc.code}
        redirect = ""
        if result.get("error") or operation.success_transition != "receipt":
            self._view_results[request_id] = {
                "method": method,
                "form": {key: form.get(key, "") for key, _ in operation.input_adapter},
                "interaction_kind": operation.interaction_kind,
                "success_transition": operation.success_transition,
                "presentation": self.present_result(
                    result, interaction_kind=operation.interaction_kind
                ),
                "result": result,
            }
            while len(self._view_results) > 128:
                self._view_results.pop(next(iter(self._view_results)))
            redirect = (
                f"/gui/{self.app_id}/?view_result={request_id}"
                f"#section-{operation.screen_id}"
            )
        return ActionOutcome(
            result=result,
            redirect=redirect,
            tool_name=schema["name"],
            interaction_kind=operation.interaction_kind,
            success_transition=operation.success_transition,
        )

    @renderer_execution
    def present_result(
        self, result: Any, *, interaction_kind: str = "command"
    ) -> dict[str, Any]:
        if isinstance(result, dict) and result.get("error"):
            return {
                "result_title": "未能完成",
                "result_tone": "error",
                "result_rows": [{"label": "原因", "value": result["error"]}],
                "result": result,
            }
        title = "查询结果" if interaction_kind == "query" else "已更新"
        labels = {
            "reservation_id": "预约编号",
            "document_id": "材料编号",
            "status": "状态",
            "start_at": "开始时间",
            "amount": "金额",
        }
        labels.update(self.package.ui.get("result_labels", {}))
        states = {
            "booked": "已预约",
            "cancelled": "已取消",
            "uploaded": "已登记",
            "settled": "已核对结清",
            "refund_requested": "已申请退款",
        }
        rows = [
            {
                "label": labels.get(key, key),
                "value": states.get(value, value) if isinstance(value, str) else value,
            }
            for key, value in result.items()
            if key in labels and isinstance(value, (str, int, float))
        ]
        return {
            "result_title": title,
            "result_tone": "success",
            "result_rows": rows,
            "result": result,
        }

    @renderer_execution
    def render_receipt(self, context: dict[str, Any]) -> str:
        if not self.package.client.receipt:
            raise ValueError(f"{self.app_id} has no business receipt surface")
        return self._render_template(self.package.client.receipt, context)

    @staticmethod
    def _coerce(
        schema: dict[str, Any],
        form: dict[str, Any],
        input_adapter: tuple[tuple[str, str], ...],
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        payload: dict[str, Any] = {}
        for product_name, payload_name in input_adapter:
            spec = properties[payload_name]
            value = form.get(product_name, "")
            if isinstance(value, str):
                value = (value.replace("\r\n", "\n").replace("\r", "\n")
                         if fields[product_name]["control"] == "textarea" else value.strip())
            if value == "" or isinstance(value, str) and not value.strip():
                if payload_name in required:
                    raise ValueError(f"请填写{product_name}")
                continue
            value = coerce_value(value, spec)
            payload[payload_name] = value
        return payload
