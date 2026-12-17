"""Versioned command and observation boundary shared by every App client."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from math import isfinite
import hashlib
import json
from typing import Any
from lifeworld.core.identifiers import new_identifier

from worldengine_sdk import PluginError

from .kernel_protocol import APP_KERNEL_PROTOCOL_ID
from .package_schema import AppOperationSpec
from ..kernel import WorldFaultedError


@dataclass(frozen=True)
class AppCommand:
    app_id: str
    action: str
    payload: dict[str, Any]
    actor_id: str
    request_id: str = ""
    protocol_id: str = APP_KERNEL_PROTOCOL_ID
    source: str = "gui"

    @property
    def tool_name(self) -> str:
        return f"{self.app_id}.{self.action}"

    def stable_request_id(self) -> str:
        return self.request_id or new_identifier()


@dataclass(frozen=True)
class AppStateUpdate:
    ok: bool
    app_id: str
    action: str
    result: dict[str, Any]
    request_id: str
    error_code: str = ""
    changed_entities: tuple[str, ...] = ()
    interaction_kind: str = "command"
    success_transition: str = "detail"
    protocol_id: str = APP_KERNEL_PROTOCOL_ID

    def as_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["changed_entities"] = list(self.changed_entities)
        return value


@dataclass(frozen=True)
class AppObservation:
    app_id: str
    version: str
    current_user: str
    current_user_name: str
    notifications: tuple[dict[str, Any], ...] = ()
    recent_activity: tuple[dict[str, Any], ...] = ()
    recent_searches: tuple[dict[str, Any], ...] = ()
    drafts: tuple[dict[str, Any], ...] = ()


class AppCommandError(Exception):
    def __init__(self, code: str, message: str, *, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.http_status = int(http_status)


class AppServiceAdapter:
    """Execute Product Contract operations against an authoritative App."""

    def __init__(self, world, tool_index: dict[str, dict[str, Any]]):
        self.world = world
        self.tool_index = tool_index
        self._packages = {}
        for app_id, app in world.apps.items():
            package = getattr(app, "_package_manifest", None)
            if package is None:
                raise RuntimeError(f"App Package was not injected for {app_id!r}")
            self._packages[app_id] = package

    def package(self, app_id: str):
        package = self._packages.get(app_id)
        if package is None:
            raise AppCommandError(
                "action_unavailable", "该功能暂时不可用", http_status=404
            )
        return package

    def operation(self, app_id: str, action: str) -> AppOperationSpec:
        package = self.package(app_id)
        try:
            return package.interaction.operation(action)
        except ValueError as exc:
            raise AppCommandError(
                "action_unavailable", "该功能暂时不可用", http_status=404
            ) from exc

    def public_view(self, app_id: str) -> dict[str, Any]:
        """Read the exact Product Contract projection owned by one App."""
        app = self.world.get_app(app_id)
        package = self.package(app_id)
        try:
            app.refresh_state()
            value = app.public_view()
        except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            from lifeworld.kernel.component_faults import ComponentUnavailable

            if isinstance(exc, ComponentUnavailable):
                raise AppCommandError(
                    "service_unavailable", "服务暂时不可用，请稍后重试", http_status=503
                ) from exc
            raise AppCommandError(
                "invalid_public_projection",
                "页面数据契约无效",
                http_status=500,
            ) from exc
        expected = set(package.interaction.public_collections)
        if not isinstance(value, dict) or set(value) != expected:
            raise AppCommandError(
                "invalid_public_projection",
                "页面数据契约无效",
                http_status=500,
            )
        return deepcopy(value)

    def _project_result(
        self,
        app_id: str,
        operation: AppOperationSpec,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        """Apply exactly the operation's current public view model.

        Declarative list actions keep their collection transport envelope and
        apply the same declared view model to each row. Any raw rejection whose
        contract omits ``error`` is an incompatible operation result, never a
        field to preserve outside the current Product Contract.
        """
        allowed = set(operation.view_model)
        if "error" in result and "error" not in allowed:
            raise AppCommandError(
                "invalid_operation_result",
                "页面数据契约无效",
                http_status=500,
            )
        package = self.package(app_id)
        if package.runtime.kind == "declarative":
            action = next(
                (row for row in package.actions if row.name == operation.name), None
            )
            if action is not None and action.kind == "list":
                rows = result.get(action.collection)
                if not isinstance(rows, list) or not all(
                    isinstance(row, dict) for row in rows
                ):
                    raise AppCommandError(
                        "invalid_operation_result",
                        "页面数据契约无效",
                        http_status=500,
                    )
                return {
                    action.collection: [
                        {
                            key: deepcopy(value)
                            for key, value in row.items()
                            if key in allowed
                        }
                        for row in rows
                    ],
                    **{
                        key: deepcopy(value)
                        for key, value in result.items()
                        if key in allowed and key != action.collection
                    },
                }
        return {key: deepcopy(value) for key, value in result.items() if key in allowed}

    @classmethod
    def _validate_value(cls, value: Any, schema: dict[str, Any]) -> None:
        type_checks = {
            "array": lambda item: isinstance(item, list),
            "boolean": lambda item: isinstance(item, bool),
            "integer": lambda item: (
                isinstance(item, int) and not isinstance(item, bool)
            ),
            "number": lambda item: (
                isinstance(item, (int, float)) and not isinstance(item, bool)
            ),
            "object": lambda item: isinstance(item, dict),
            "string": lambda item: isinstance(item, str),
        }
        expected = schema["type"]
        if not type_checks[expected](value):
            raise AppCommandError(
                "field_validation", "请检查填写内容的格式", http_status=422
            )
        if expected == "number" and not isfinite(value):
            raise AppCommandError(
                "field_validation", "请填写有效的有限数值", http_status=422
            )
        if "enum" in schema and value not in schema["enum"]:
            raise AppCommandError(
                "field_validation", "请从当前可用选项中选择", http_status=422
            )
        if isinstance(value, str) and (
            len(value) < int(schema.get("minLength", 0))
            or ("maxLength" in schema and len(value) > int(schema["maxLength"]))
        ):
            raise AppCommandError(
                "field_validation", "请检查填写内容的长度", http_status=422
            )
        if isinstance(value, list):
            if len(value) < int(schema.get("minItems", 0)) or (
                "maxItems" in schema and len(value) > int(schema["maxItems"])
            ):
                raise AppCommandError(
                    "field_validation", "请检查所选项目数量", http_status=422
                )
            item_schema = schema.get("items")
            if item_schema is not None:
                for item in value:
                    cls._validate_value(item, item_schema)
        if isinstance(value, dict) and "properties" in schema:
            properties = schema["properties"]
            unknown = set(value) - set(properties)
            missing = set(schema["required"]) - set(value)
            if unknown or missing:
                raise AppCommandError(
                    "field_validation", "请检查项目字段", http_status=422
                )
            for name, item in value.items():
                cls._validate_value(item, properties[name])
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if ("minimum" in schema and value < schema["minimum"]) or (
                "maximum" in schema and value > schema["maximum"]
            ):
                raise AppCommandError(
                    "field_validation", "请检查填写数值的范围", http_status=422
                )

    @staticmethod
    def _validate_payload(
        operation: AppOperationSpec, payload: dict[str, Any], *, allow_private: bool
    ) -> None:
        schema = operation.input_schema
        properties = schema["properties"]
        allowed = set(properties)
        if allow_private:
            allowed.add("document_handle")
        unknown = set(payload) - allowed
        missing = set(schema["required"]) - set(payload)
        if unknown or missing:
            raise AppCommandError(
                "field_validation", "请检查必填项和填写格式", http_status=422
            )
        for name, value in payload.items():
            if name == "document_handle":
                if not isinstance(value, str) or not value:
                    raise AppCommandError(
                        "field_validation", "上传材料无效", http_status=422
                    )
                continue
            AppServiceAdapter._validate_value(value, properties[name])

    def _method(self, command: AppCommand):
        if command.protocol_id != APP_KERNEL_PROTOCOL_ID:
            raise AppCommandError(
                "unsupported_client",
                "当前客户端版本过旧，请更新后重试",
                http_status=409,
            )
        app = self.world.get_app(command.app_id)
        if command.actor_id != app.current_user:
            raise AppCommandError(
                "permission_denied", "当前账户无权执行此操作", http_status=403
            )
        if command.tool_name not in self.tool_index:
            raise AppCommandError(
                "action_unavailable", "该功能暂时不可用", http_status=404
            )
        operation = self.operation(command.app_id, command.action)
        method = getattr(app, command.action, None)
        if not callable(method):
            raise AppCommandError(
                "action_unavailable", "该功能暂时不可用", http_status=404
            )
        self._validate_payload(
            operation, command.payload, allow_private=command.source == "gui"
        )
        return app, method, operation

    def _invoke(self, method, payload: dict[str, Any]) -> dict[str, Any]:
        from ..kernel.component_faults import ComponentUnavailable

        try:
            result = method(**payload)
        except ComponentUnavailable as exc:
            raise AppCommandError(
                "service_unavailable", "服务暂时不可用，请稍后重试", http_status=503
            ) from exc
        except PluginError as exc:
            # Runtime failures also use PluginError, but a faulted World is not
            # a business rejection. Keep incident details behind this boundary.
            if self.world.kernel.faulted:
                raise AppCommandError(
                    "service_unavailable",
                    "服务暂时不可用，请稍后重试",
                    http_status=503,
                ) from exc
            conflicts = {
                "conflict",
                "quote_changed",
                "idempotency_conflict",
                "revision_conflict",
                "dataset_revision_conflict",
            }
            raise AppCommandError(
                exc.code,
                exc.message,
                http_status=409 if exc.code in conflicts else 422,
            ) from exc
        except ValueError as exc:
            from ..authoring.schema import AuthoringError

            if isinstance(exc, AuthoringError):
                raise AppCommandError(
                    "invalid_operation_result",
                    "服务数据暂时无法处理，请稍后重试",
                    http_status=500,
                ) from exc
            raise AppCommandError(
                "field_validation", "请检查填写内容后重试", http_status=422
            ) from exc
        except KeyError as exc:
            raise AppCommandError(
                "record_not_found", "相关记录不存在或已失效", http_status=404
            ) from exc
        except WorldFaultedError as exc:
            raise AppCommandError(
                "service_unavailable",
                "服务暂时不可用，请稍后重试",
                http_status=503,
            ) from exc
        if not isinstance(result, dict):
            result = {"result": result}
        return result

    def execute(self, command: AppCommand) -> AppStateUpdate:
        app, method, operation = self._method(command)
        request_id = command.stable_request_id()
        signature = hashlib.sha256(
            json.dumps(
                [command.actor_id, command.app_id, command.action, command.payload],
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            ).encode()
        ).hexdigest()
        if operation.interaction_kind != "query":
            cached = app.get_receipt(request_id)
            if cached is not None:
                if cached.pop("_request_fingerprint", None) != signature:
                    raise AppCommandError(
                        "conflict",
                        "该提交编号已用于其他内容，请刷新后重新提交",
                        http_status=409,
                    )
                cached.setdefault("interaction_kind", operation.interaction_kind)
                cached.setdefault("success_transition", operation.success_transition)
                cached["changed_entities"] = tuple(cached.get("changed_entities", ()))
                return AppStateUpdate(**cached)

        from ..authoring.program import request_context

        token = request_context.set(request_id)
        try:
            raw_result = self._invoke(method, command.payload)
        finally:
            request_context.reset(token)
        error = raw_result.get("error")
        if operation.interaction_kind == "query":
            app.record_search(command.action, command.payload)
        elif error:
            app.save_draft(command.action, command.payload)

        changed_entities = ()
        if not error and operation.interaction_kind != "query":
            changed_entities = tuple(
                str(value)
                for key, value in raw_result.items()
                if (key.endswith("_id") or key == "ref")
                and isinstance(value, (str, int))
            )
        result = self._project_result(app.app_id, operation, raw_result)
        update = AppStateUpdate(
            ok=not bool(error),
            app_id=app.app_id,
            action=command.action,
            result=result,
            request_id=request_id,
            error_code="business_rejected" if error else "",
            changed_entities=changed_entities,
            interaction_kind=operation.interaction_kind,
            success_transition=operation.success_transition,
        )
        if operation.interaction_kind != "query":
            app.remember_receipt(
                request_id, {**update.as_dict(), "_request_fingerprint": signature}
            )
            app.record_activity(command.action, ok=update.ok, source=command.source)
        return update

    def read_view(
        self, app_id: str, action: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Read a declared query without producing history, receipts, or drafts."""
        app = self.world.get_app(app_id)
        command = AppCommand(
            app_id=app_id,
            action=action,
            payload=payload or {},
            actor_id=app.current_user or "",
            source="render",
        )
        _app, method, operation = self._method(command)
        if operation.interaction_kind != "query":
            raise AppCommandError(
                "invalid_view_query", "页面数据暂时不可用", http_status=500
            )
        return self._project_result(
            app_id, operation, self._invoke(method, command.payload)
        )

    def observe(self, app_id: str) -> AppObservation:
        app = self.world.get_app(app_id)
        package = getattr(app, "_package_manifest", None)
        if package is None:
            raise RuntimeError(f"App Package was not injected for {app_id!r}")
        current_user = app.current_user
        expected_user = self.world.ctx.current_user
        if (
            not isinstance(current_user, str)
            or not current_user
            or current_user != current_user.strip()
            or not isinstance(expected_user, str)
            or not expected_user
            or current_user != expected_user
        ):
            raise AppCommandError(
                "invalid_app_observation",
                "页面账户状态无效",
                http_status=500,
            )
        version = package.version
        notifications = ()
        if self.world.ctx.has_system("communication") and app.current_user:
            notifications = tuple(
                message
                for message in self.world.get_system("communication").get_notifications(
                    app.current_user
                )
                if str(message.get("app_id", "")) == app_id
            )[-12:]
        client_state = app.client_state
        return AppObservation(
            app_id=app_id,
            version=version,
            current_user=current_user,
            current_user_name=self.world.ctx.current_user_name,
            notifications=notifications,
            recent_activity=tuple(client_state["recent_activity"][-12:]),
            recent_searches=tuple(client_state["recent_searches"][-12:]),
            drafts=tuple(client_state["drafts"][-12:]),
        )
