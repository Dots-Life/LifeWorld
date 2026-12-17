from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .business_presentation import (
    catalog_card,
    catalog_label,
    format_business_time,
    result_rows,
)
from .renderer import BaseRenderer
from .surface import ActionOutcome, SectionSpec


_CONTROL_INPUT_TYPES = {
    "address": "text",
    "checkbox": "checkbox",
    "date": "date",
    "datetime_parts": "datetime-local",
    "entity_picker": "text",
    "file": "file",
    "line_items": "text",
    "number": "number",
    "select": "text",
    "structured_items": "hidden",
    "text": "text",
    "textarea": "text",
    "time": "time",
}


class BusinessRenderer(BaseRenderer):
    """Shared implementation for explicit, app-owned business surfaces."""

    pages: dict[str, str] = {}
    sections: tuple[SectionSpec, ...] = ()

    def __init__(self, context):
        super().__init__(context)
        self._form_grants: dict[str, dict[str, str]] = {}
        self._view_results: dict[str, dict[str, Any]] = {}
        self._entity_options: dict[str, dict[str, str]] = {}

    @property
    def timezone_name(self) -> str:
        return self._timezone_name

    def summary_cards(self):
        return []

    def render_index(self, **params: Any) -> dict[str, Any]:
        self._remember_public_entity_options()
        schemas = self.operation_schemas()
        declared = [method for section in self.sections for method in section.actions]
        duplicates = sorted(
            {method for method in declared if declared.count(method) > 1}
        )
        missing = sorted(set(schemas) - set(declared))
        unknown = sorted(set(declared) - set(schemas))
        if duplicates or missing or unknown:
            raise ValueError(
                "invalid GUI surface contract "
                f"duplicates={duplicates} missing={missing} unknown={unknown}"
            )

        sections = []
        for spec in self.sections:
            sections.append(
                {
                    "id": f"section-{spec.key}",
                    "label": spec.label,
                    "intro": spec.intro,
                    "empty_text": spec.empty_text,
                    "catalogs": [
                        self._catalog_group(collection)
                        for collection in spec.catalog_fields
                    ],
                    "actions": [
                        self._present_action(method, schemas[method])
                        for method in spec.actions
                    ],
                }
            )

        summaries = self.summary_cards()

        observation = self.observe()
        notifications = []
        for message in reversed(observation.notifications):
            notifications.append(
                {
                    "title": str(message.get("title", "服务通知")),
                    "body": str(message.get("body", "")),
                    "at": format_business_time(
                        str(message.get("at", "")),
                        timezone_name=self.timezone_name,
                    ),
                    "unread": not bool(message.get("read", False)),
                    "deep_link": (
                        str(message.get("deep_link", ""))
                        if str(message.get("deep_link", "")).startswith(
                            f"/gui/{self.app_id}/"
                        )
                        else ""
                    ),
                }
            )
            if len(notifications) == 6:
                break

        activity = []
        for item in reversed(observation.recent_activity[-8:]):
            method = str(item.get("action", ""))
            try:
                operation = self.manifest.interaction.operation(method)
            except Exception:
                continue
            label = str(operation.ui["result"]["title"]).removesuffix("结果")
            activity.append(
                {
                    "label": label,
                    "ok": bool(item.get("ok", False)),
                    "at": format_business_time(
                        str(item.get("at", "")), timezone_name=self.timezone_name
                    ),
                }
            )
        context = {
            "visual_hint": self.visual_hint,
            "hero_kicker": self.hero_kicker,
            "sections": sections,
            "summaries": summaries,
            "notifications": notifications,
            "notification_count": sum(1 for item in notifications if item["unread"]),
            "activity": activity,
            "product_update": self._view_results.pop(
                str(params.get("view_result", "")), None
            ),
            "manifest": self.manifest.public_dict(),
        }
        update = context.get("product_update")
        if isinstance(update, dict):
            self._remember_entity_options(update.get("result"))
            self._populate_entity_choices(context["sections"])
        return context

    def action(self, method: str, form: dict[str, Any]) -> ActionOutcome:
        handler = getattr(self, f"action_{method}", None)
        if handler is None:
            return ActionOutcome({"error": "该功能暂时不可用，请返回后重试"})
        outcome = handler(dict(form))
        if not isinstance(outcome, ActionOutcome):
            raise TypeError("business GUI action must return ActionOutcome")
        return outcome

    def action_submit(self, form: dict[str, Any]) -> ActionOutcome:
        token = str(form.pop("_action", "")).strip()
        request_id = str(form.pop("_request_id", "")).strip()
        grant = self._form_grants.get(request_id)
        if grant is None or grant["token"] != token:
            return ActionOutcome({"error": "页面已过期，请返回应用刷新后重新办理"})
        schema = next(
            (
                item
                for item in self.operation_schemas().values()
                if self._action_token(item["name"].split(".", 1)[1]) == token
            ),
            None,
        )
        if schema is None:
            return ActionOutcome({"error": "该功能暂时不可用，请返回后重试"})

        method = schema["name"].split(".", 1)[1]
        operation = self.manifest.interaction.operation(method)
        args: dict[str, Any] = {}
        uploaded_document = ""
        properties = schema.get("input_schema", {}).get("properties", {})
        required = set(schema.get("input_schema", {}).get("required", []))
        for product_name, payload_name in operation.input_adapter:
            spec = properties[payload_name]
            field_label = str(operation.ui["fields"][product_name]["label"])
            control = str(operation.ui["fields"][product_name]["control"])
            value = form.get(product_name, "")
            if isinstance(value, dict) and value.get("document_id"):
                uploaded_document = str(value["document_id"])
                value = str(value.get("display_name", ""))
            field_type = spec.get("type", "string")
            if field_type in {"object", "array"} and control == "structured_items":
                try:
                    value = self._parse_structured_items(value)
                except (TypeError, ValueError, json.JSONDecodeError):
                    return ActionOutcome({"error": f"{field_label}填写格式不正确"})
            elif isinstance(value, list):
                value = [str(item).strip() for item in value if str(item).strip()]
            elif isinstance(value, str):
                value = (value.replace("\r\n", "\n").replace("\r", "\n")
                         if control == "textarea" else value.strip())
            if value in ("", []) or isinstance(value, str) and not value.strip():
                if payload_name in required:
                    return ActionOutcome({"error": f"请填写{field_label}"})
                continue
            try:
                if field_type == "integer":
                    value = int(value)
                elif field_type == "number":
                    value = float(value)
                elif field_type == "boolean":
                    value = str(value).lower() in {"1", "true", "yes", "on"}
                elif (
                    field_type in {"object", "array"} and control != "structured_items"
                ):
                    value = self._parse_line_items(value)
                elif isinstance(value, list) and control != "structured_items":
                    value = ",".join(value)
            except (TypeError, ValueError, json.JSONDecodeError):
                return ActionOutcome({"error": f"{field_label}填写格式不正确"})
            args[payload_name] = value
        if uploaded_document:
            args["document_handle"] = uploaded_document

        payload_digest = hashlib.sha256(
            json.dumps(
                args, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        if grant["payload_digest"] and grant["payload_digest"] != payload_digest:
            return ActionOutcome({"error": "该表单已提交，请返回应用刷新后重新办理"})
        grant["payload_digest"] = payload_digest
        result = self.call_tool(
            schema["name"], args, request_id=request_id, source="gui"
        )
        redirect = ""
        if result.get("error") or operation.success_transition != "receipt":
            self._view_results[request_id] = {
                "method": method,
                "screen_id": operation.screen_id,
                "interaction_kind": operation.interaction_kind,
                "success_transition": operation.success_transition,
                "presentation": self.present_result(
                    result,
                    interaction_kind=operation.interaction_kind,
                    method=method,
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

    def present_result(
        self,
        result: Any,
        *,
        interaction_kind: str = "command",
        method: str = "",
    ) -> dict[str, Any]:
        title, tone, rows = result_rows(result, timezone_name=self.timezone_name)
        if tone != "error" and method:
            operation = self.manifest.interaction.operation(method)
            title = str(operation.ui["result"]["title"])
        return {"result_title": title, "result_tone": tone, "result_rows": rows}

    def _present_action(self, method: str, schema: dict[str, Any]) -> dict[str, Any]:
        properties = schema.get("input_schema", {}).get("properties", {})
        required = set(schema.get("input_schema", {}).get("required", []))
        operation = self.manifest.interaction.operation(method)
        fields = []
        for product_name, payload_name in operation.input_adapter:
            spec = properties[payload_name]
            field_ui = operation.ui["fields"][product_name]
            schema_type = spec.get("type", "string")
            control = str(field_ui["control"])
            choices = [
                {"value": str(item["value"]), "label": str(item["label"])}
                for item in field_ui.get("options", [])
                if isinstance(item, dict) and "value" in item and "label" in item
            ]
            if control == "entity_picker" and not choices:
                choices = self._entity_choices(product_name, method=method)
            fields.append(
                {
                    "name": product_name,
                    "control": control,
                    "type": schema_type,
                    "input_type": _CONTROL_INPUT_TYPES[control],
                    "accept": (
                        ".pdf,.png,.jpg,.jpeg,.doc,.docx" if control == "file" else ""
                    ),
                    "required": payload_name in required,
                    "label": str(field_ui["label"]),
                    "placeholder": str(field_ui.get("placeholder", "")),
                    "choices": choices,
                    "multiple": bool(field_ui.get("multiple", False)),
                    "textarea": control in {"textarea", "line_items"},
                    "hidden": control == "structured_items",
                    "min": spec.get("minimum"),
                    "max": spec.get("maximum"),
                }
            )
        title = str(operation.ui["result"]["title"]).removesuffix("结果")
        token = self._action_token(method)
        action_kind = "search" if operation.interaction_kind == "query" else "task"
        request_id = __import__("uuid").uuid4().hex
        self._form_grants[request_id] = {
            "token": token,
            "payload_digest": "",
        }
        while len(self._form_grants) > 256:
            self._form_grants.pop(next(iter(self._form_grants)))
        return {
            "id": f"action-{token}",
            "operation": method,
            "token": token,
            "request_id": request_id,
            "title": title,
            "description": next(
                (
                    str(field_ui.get("help"))
                    for field_ui in operation.ui["fields"].values()
                    if str(field_ui.get("help", "")).strip()
                ),
                title,
            ),
            "button": "查询" if operation.interaction_kind == "query" else "提交",
            "fields": fields,
            "has_file": any(field["input_type"] == "file" for field in fields),
            "kind": action_kind,
            "confirm": operation.interaction_kind != "query",
            "interaction_kind": operation.interaction_kind,
            "success_transition": operation.success_transition,
            "loading_policy": operation.loading_policy,
            "error_mapping": dict(operation.error_mapping),
        }

    def _catalog_group(self, collection: str) -> dict[str, Any]:
        if collection not in self.manifest.interaction.public_collections:
            raise ValueError(
                f"collection is absent from public view model: {collection}"
            )
        value = self.public_collection(collection)
        if isinstance(value, dict):
            records = list(value.values())
        elif isinstance(value, (list, tuple)):
            records = value
        else:
            raise TypeError(
                f"public collection must be a record collection: "
                f"{self.app_id}.{collection}"
            )
        cards = []
        for record in records[:24]:
            if not isinstance(record, dict):
                continue
            card = catalog_card(
                self.app_id,
                collection,
                record,
                timezone_name=self.timezone_name,
            )
            if card is not None:
                cards.append(card)
        return {"name": catalog_label(collection), "cards": cards}

    def _declared_entity_fields(self) -> set[str]:
        fields: set[str] = set()
        for operation in self.manifest.interaction.operations:
            for product_name, _payload_name in operation.input_adapter:
                ui = operation.ui["fields"][product_name]
                source = ui.get("source") or {}
                if (
                    ui.get("control") == "entity_picker"
                    and source.get("kind") == "declared"
                    and source.get("field") == product_name
                ):
                    fields.add(product_name)
        return fields

    @staticmethod
    def _entity_label(record: dict[str, Any], field_name: str, value: str) -> str:
        preferred = (
            "name",
            "title",
            "product_name",
            "merchant_name",
            "store_name",
            "organization_name",
            "hospital",
            "subject",
            "doc_name",
            "service_name",
            "flight_number",
            "train_number",
        )
        label = next(
            (
                str(record[key]).strip()
                for key in preferred
                if str(record.get(key, "")).strip()
            ),
            "",
        )
        if not label:
            return value
        qualifiers = []
        for key in ("category", "specialty", "room_type", "status"):
            text = str(record.get(key, "")).strip()
            if text and text != label and text not in qualifiers:
                qualifiers.append(text)
        if field_name == "worker_id":
            try:
                effective_rate = float(record.get("effective_hourly_rate", 0) or 0)
                subsidy_rate = float(record.get("subsidy_rate", 0) or 0)
            except (TypeError, ValueError):
                effective_rate = subsidy_rate = 0
            if effective_rate > 0:
                qualifiers.append(f"¥ {effective_rate:.2f}/小时起")
            if subsidy_rate > 0:
                qualifiers.append(f"已减免 {subsidy_rate:.0%}")
        if field_name in {"order_id", "booking_id", "payment_ref", "work_order_id"}:
            qualifiers.append(value)
        suffix = f"（{'，'.join(qualifiers[:2])}）" if qualifiers else ""
        return f"{label}{suffix}"

    def _remember_entity_options(self, value: Any) -> None:
        fields = self._declared_entity_fields()
        if not fields:
            return
        stack = [value]
        while stack:
            current = stack.pop()
            if isinstance(current, dict):
                for field_name in fields:
                    raw = current.get(field_name)
                    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
                        ident = str(raw).strip()
                        if ident:
                            label = self._entity_label(current, field_name, ident)
                            options = self._entity_options.setdefault(field_name, {})
                            existing = options.get(ident)
                            # Nested technical metadata often repeats an id
                            # without the public name carried by its parent.
                            # Never let that poorer projection erase a label.
                            if existing is None or label != ident:
                                options[ident] = label
                stack.extend(current.values())
            elif isinstance(current, (list, tuple)):
                stack.extend(current)

    def _remember_public_entity_options(self) -> None:
        for value in self.public_view().values():
            self._remember_entity_options(value)

    def _entity_choices(
        self, field_name: str, *, method: str = ""
    ) -> list[dict[str, str]]:
        del method
        values = getattr(self, "_entity_options", {}).get(field_name, {})
        return [
            {"value": ident, "label": label}
            for ident, label in sorted(
                values.items(), key=lambda item: (item[1], item[0])
            )
        ]

    def _populate_entity_choices(self, sections: list[dict[str, Any]]) -> None:
        for section in sections:
            for action in section["actions"]:
                for field in action["fields"]:
                    if field["control"] == "entity_picker" and not field["choices"]:
                        field["choices"] = self._entity_choices(
                            field["name"], method=action["operation"]
                        )

    @staticmethod
    def _parse_line_items(value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item) for item in value]
        text = str(value).strip()
        if text.startswith("["):
            parsed = json.loads(text)
            if not isinstance(parsed, list):
                raise ValueError("items must be a list")
            return [str(item) for item in parsed]
        items = []
        for line in text.replace("，", ",").splitlines():
            for entry in line.split(","):
                entry = entry.strip()
                if not entry:
                    continue
                match = re.fullmatch(r"(.+?)\s*(?:×|x|\*)\s*(\d+)", entry)
                if match is None:
                    items.append(entry)
                    continue
                items.extend([match.group(1).strip()] * int(match.group(2)))
        if not items:
            raise ValueError("empty item list")
        return items

    @staticmethod
    def _parse_structured_items(value: Any) -> list[Any]:
        parsed = value if isinstance(value, list) else json.loads(str(value).strip())
        if not isinstance(parsed, list):
            raise ValueError("structured items must be a list")
        return parsed
