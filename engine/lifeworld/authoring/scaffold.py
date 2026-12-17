"""Runnable author starting points using only published Engine capabilities."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .access import reference_expressions
from .contracts import capability
from .schema import array_schema as arr
from .schema import nullable
from .schema import object_schema as obj

TEXT = {"type": "string"}
NUMBER = {"type": "number"}
INTEGER = {"type": "integer"}
BOOL = {"type": "boolean"}
ARCHETYPES = ("information", "catalog")


def ref(path):
    return {"$ref": path}


def mapped(path, fields):
    return {
        "$map": {
            "items": ref(path),
            "as": "row",
            "value": {name: ref("row." + name) for name in fields},
        }
    }


def operation(name, title, inputs, labels, output, result, *, reads=(), writes=()):
    actions = {
        "name": name,
        "description": title,
        "kind": "kernel",
        "input_schema": inputs,
        "program": {
            "reads": list(reads),
            "writes": list(writes),
            "result": result,
            "output_schema": output,
        },
    }
    ui_fields = {}
    for field, spec in inputs["properties"].items():
        ui_fields[field] = {
            "control": "datetime_local"
            if field == "start_at"
            else "number"
            if spec["type"] in {"number", "integer"}
            else "text",
            "label": labels[field],
            "placeholder": "",
            "help": "",
            "multiple": False,
            "options": [],
            "source": {"kind": "none"},
        }
    product = {
        "name": name,
        "interaction_kind": "command" if writes else "query",
        "screen_id": "main",
        "success_transition": "detail" if writes else "stay",
        "view_model": list(output["properties"]) + ["error", "error_code"],
        "input_adapter": {k: k for k in inputs["properties"]},
        "loading_policy": "button" if writes else "inline",
        "idempotency_policy": "request_id" if writes else "query",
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
            "fields": ui_fields,
            "result": {
                "layout": "card",
                "title": title,
                "empty_text": "当前没有相关记录",
            },
            "refresh": {"mode": "manual", "while_statuses": []},
        },
    }
    return actions, product


def step(name, cap, payload, resource=""):
    if not resource:
        inputs = list(reference_expressions(cap, payload))
        if inputs and inputs[0] is not None:
            resource = inputs[0]
        elif "organization_ref" in payload:
            resource = payload["organization_ref"]
        elif cap == "document.register":
            resource = "document:new"
        else:
            resource = {"$concat": ["user:", ref("actor.id")]}
    return {"id": name, "capability": cap, "payload": payload, "resource_ref": resource}


def scaffold_app(destination, *, app_id, name, archetype):
    root = Path(destination).resolve()
    if archetype not in ARCHETYPES or not re.fullmatch(
        r"[a-z][a-z0-9_-]{1,47}", app_id
    ):
        raise ValueError("valid app_id and archetype required")
    if root.exists():
        raise FileExistsError(f"destination already exists: {root}")
    org, place = "organization:author:" + app_id, "place:author:" + app_id
    operations, configuration, config_fields = [], {}, {}
    extra_data = []
    selections = []

    def op(*args, **kwargs):
        operations.append(operation(*args, **kwargs))

    if archetype == "information":
        configuration, config_fields = {"area": place}, {"area": TEXT}
        extra_data = [
            (
                "environment_conditions",
                {
                    "area_id": place,
                    "weather": "clear",
                    "source": "author-fixture",
                    "confidence": 1.0,
                },
            )
        ]
        op(
            "today",
            "查看当地天气",
            obj({"area": TEXT}),
            {"area": "地区名称"},
            obj(
                {
                    "area": TEXT,
                    "weather": TEXT,
                    "temperature_c": nullable(NUMBER),
                    "observed_at": TEXT,
                },
                ["area", "weather", "temperature_c", "observed_at"],
            ),
            {
                "area": ref("steps.weather.area"),
                "weather": ref("steps.weather.weather"),
                "temperature_c": ref("steps.weather.temperature_c"),
                "observed_at": ref("steps.weather.updated_at"),
            },
            reads=[
                step(
                    "weather",
                    "weather.observation.read",
                    {
                        "area": {
                            "$coalesce": [ref("input.area"), ref("configuration.area")]
                        }
                    },
                )
            ],
        )
    elif archetype == "catalog":
        configuration, config_fields = (
            {"provider_ref": org, "channel": app_id},
            {"provider_ref": TEXT, "channel": TEXT},
        )
        output = capability("organization.storefront.search").output_schema
        op(
            "browse",
            "浏览店铺商品",
            obj({"query": TEXT}),
            {"query": "商品关键词"},
            output,
            {"storefronts": ref("steps.store.storefronts")},
            reads=[
                step(
                    "store",
                    "organization.storefront.search",
                    {
                        "query": {"$coalesce": [ref("input.query"), ""]},
                        "organization_ref": ref("configuration.provider_ref"),
                        "app_id": ref("configuration.channel"),
                    },
                )
            ],
        )
        extra_data = [
            (
                "supply_links",
                {
                    "link_id": "supply:author:" + app_id,
                    "organization_ref": org,
                    "sku_ref": "sku:author:" + app_id,
                    "inventory_ref": "inventory:author:" + app_id,
                    "facility_ref": org,
                    "relationship": "owned",
                },
            ),
            (
                "storefronts",
                {
                    "storefront_id": "storefront:author:" + app_id,
                    "organization_ref": org,
                    "app_id": app_id,
                    "channel": app_id,
                    "name": name + "直营店",
                    "place_ref": place,
                    "offer_refs": ["offer:author:" + app_id],
                    "service_resource_refs": [],
                    "contact_role_ids": [],
                },
            ),
            (
                "products",
                {
                    "product_id": "product:author:" + app_id,
                    "name": "轻便日用背包",
                    "category": "日用",
                    "brand": name,
                },
            ),
            (
                "skus",
                {
                    "sku_id": "sku:author:" + app_id,
                    "product_ref": "product:author:" + app_id,
                    "name": "砂岩色 / 18L",
                },
            ),
            (
                "inventory",
                {
                    "item_id": "inventory:author:" + app_id,
                    "total": 12,
                    "available": 12,
                    "sku_ref": "sku:author:" + app_id,
                    "facility_ref": org,
                    "area": place,
                    "category": "日用",
                    "unit": "件",
                },
            ),
            (
                "catalog_offers",
                {
                    "offer_id": "offer:author:" + app_id,
                    "provider_ref": org,
                    "name": "轻便日用背包 · 砂岩色 18L",
                    "category": "日用",
                    "price": 169,
                    "currency": "CNY",
                    "area": place,
                    "product_ref": "product:author:" + app_id,
                    "sku_ref": "sku:author:" + app_id,
                    "channel": app_id,
                    "attributes": {"inventory_ref": "inventory:author:" + app_id},
                },
            ),
        ]
    elif archetype == "booking":
        resource = "reservation-resource:author:" + app_id
        configuration, config_fields = {"resource_id": resource}, {"resource_id": TEXT}
        fields = {
            "reservation_id": TEXT,
            "title": TEXT,
            "status": TEXT,
            "start_at": TEXT,
            "end_at": TEXT,
        }
        op(
            "appointments",
            "查看我的预约",
            obj({}),
            {},
            obj({"reservations": arr(obj(fields, fields))}, ["reservations"]),
            {"reservations": mapped("steps.appointments.reservations", fields)},
            reads=[step("appointments", "reservation.list", {})],
        )
        op(
            "book",
            "预约服务时间",
            obj(
                {
                    "start_at": TEXT,
                    "duration_minutes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 1440,
                    },
                },
                ["start_at", "duration_minutes"],
            ),
            {
                "start_at": "开始时间（如 2026-09-07T10:00:00+08:00）",
                "duration_minutes": "服务时长（分钟）",
            },
            obj(
                {"reservation_id": TEXT, "status": TEXT, "start_at": TEXT},
                ["reservation_id", "status", "start_at"],
            ),
            {k: ref("commit." + k) for k in ("reservation_id", "status", "start_at")},
            writes=[
                step(
                    "booking",
                    "reservation.book",
                    {
                        "resource_id": ref("configuration.resource_id"),
                        "start_at": ref("input.start_at"),
                        "duration_minutes": ref("input.duration_minutes"),
                        "title": name + " · 到店服务",
                    },
                )
            ],
        )
        op(
            "cancel",
            "取消预约",
            obj({"reservation_id": TEXT}, ["reservation_id"]),
            {"reservation_id": "预约编号"},
            obj({"reservation_id": TEXT, "status": TEXT}, ["reservation_id", "status"]),
            {
                "reservation_id": ref("commit.reservation_id"),
                "status": ref("commit.status"),
            },
            writes=[
                step(
                    "cancel",
                    "reservation.cancel",
                    {"reservation_id": ref("input.reservation_id")},
                )
            ],
        )
        operations[-1][1]["ui"]["fields"]["reservation_id"].update(
            control="entity_picker",
            source={"kind": "declared", "field": "reservation_id"},
        )
        selections = [
            {
                "operation": "cancel",
                "field": "reservation_id",
                "source_id_field": "reservation_id",
                "source": {
                    "kind": "query",
                    "app_id": app_id,
                    "operation": "appointments",
                    "path": "reservations[].reservation_id",
                },
                "scope": "current_user",
                "revalidation": "authoritative_on_submit",
            }
        ]
        extra_data = [
            (
                "reservation_resources",
                {
                    "resource_id": resource,
                    "owner_ref": org,
                    "name": name + "服务室",
                    "capacity": 1,
                    "opening_hours": {"default": [[9, 18]]},
                },
            )
        ]
    else:
        fields = {
            "document_id": TEXT,
            "name": TEXT,
            "document_type": TEXT,
            "valid": BOOL,
            "expires_at": TEXT,
        }
        op(
            "documents",
            "查看我的材料",
            obj({}),
            {},
            obj({"documents": arr(obj(fields, fields))}, ["documents"]),
            {"documents": mapped("steps.documents.documents", fields)},
            reads=[step("documents", "document.list", {})],
        )
        op(
            "register",
            "登记材料",
            obj(
                {"name": TEXT, "document_type": TEXT, "summary": TEXT},
                ["name", "document_type"],
            ),
            {"name": "材料名称", "document_type": "材料类型", "summary": "材料摘要"},
            obj({"document_id": TEXT, "status": TEXT}, ["document_id", "status"]),
            {"document_id": ref("commit.document_id"), "status": ref("commit.status")},
            writes=[
                step(
                    "register",
                    "document.register",
                    {
                        "name": ref("input.name"),
                        "document_type": ref("input.document_type"),
                        "summary": {"$coalesce": [ref("input.summary"), ""]},
                    },
                )
            ],
        )
    queries = [p["name"] for _, p in operations if p["interaction_kind"] == "query"]
    commands = [p["name"] for _, p in operations if p["interaction_kind"] != "query"]
    journey = {
        "discovery": [queries[0]],
        "detail": [],
        "selection": [],
        "confirmation": commands[:1],
        "status": [],
        "notification": [],
        "cancellation": ["cancel"] if archetype == "booking" else [],
        "recovery": [],
    }
    exemptions = {
        key: reason
        for key, reason in {
            "detail": "列表直接展示本应用提供的完整记录摘要；当前产品没有另设详情页面。",
            "status": "记录的当前状态直接显示在首页列表，刷新同一查询即可查看最新状态。",
            "recovery": "查询或提交失败保留当前表单，在同一页面刷新数据、修改输入后重试，不单设恢复业务。",
            "selection": "查询结果直接显示当前可用条目；需要操作已有记录时，从这些条目中选择，提交时重新校验。",
            "confirmation": "本应用提供信息查询和浏览，不提交产生履约义务的交易，因此没有交易确认步骤。",
            "notification": "当前版本通过刷新记录列表查看更新，没有单独的消息订阅或推送服务。",
            "cancellation": "当前操作不产生可撤销的预约、支付或履约承诺，因此不提供取消业务。",
        }.items()
        if not journey[key]
    }
    caps = sorted(
        {
            s["capability"]
            for a, _ in operations
            for phase in ("reads", "writes")
            for s in a["program"][phase]
        }
    )
    permissions = {
        "kernel": [{"capability": c, "resources": ["*"]} for c in caps],
        "peers": [],
    }
    package = {
        "schema_id": "lifeworld.app-package",
        "app_kernel_protocol_id": "lifeworld.app-kernel",
        "app_id": app_id,
        "display_name": name,
        "version": "1.0.0",
        "category": {
            "information": "生活信息",
            "catalog": "商品浏览",
            "booking": "预约服务",
            "documents": "个人材料",
        }[archetype],
        "domain": app_id + ".local",
        "operating_model": "provider_portal"
        if archetype == "booking"
        else "public_service"
        if archetype in {"information", "catalog"}
        else "local_personal",
        "runtime": {"kind": "declarative"},
        "client": {
            "root": "client",
            "entrypoint": "index.html",
            "icon": "icon.svg",
            "assets": ["brand.css"],
        },
        "supported_interfaces": ["gui", "cli"],
        "requested_permissions": permissions,
        "actions": [a for a, _ in operations],
        "actor_policies": [],
        "interaction": {
            "screens": ["main"],
            "operations": [p for _, p in operations],
            "public_collections": [],
        },
        "configuration_schema": obj(config_fields, config_fields),
        "product_contract": {
            "mental_model": {
                "information": "查询当地当前天气与观测时间，为日常出行提供参考。",
                "catalog": "浏览商家当前在售商品、规格和价格，了解可选商品。",
                "booking": "预约到店服务时间，查看已有预约并取消不再需要的时段。",
                "documents": "登记和查找个人材料，核对材料类型与有效状态。",
            }[archetype],
            "entry_screen": "main",
            "navigation": {"main": "首页"},
            "journey": journey,
            "phase_exemptions": exemptions,
            "notification": "记录列表显示当前业务状态，点击刷新可查看最新记录。",
            "error_recovery": "失败时保留当前页面与输入；先刷新记录再重试，避免使用已经失效的记录。",
            "presentation_bindings": [],
            "selection_bindings": selections,
        },
        "ui": {
            "pages": {
                "index": {
                    "template": "index.html",
                    "parameter_schema": obj({}),
                    "queries": [
                        {"id": "main", "operation": queries[0], "arguments": {}}
                    ],
                }
            }
        },
    }
    root.mkdir(parents=True)
    client = root / "client"
    client.mkdir()

    def write(path, value):
        (root / path).write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    write("app.json", package)
    data = [
        (
            "places",
            {
                "place_id": place,
                "name": name + "服务区",
                "city": "海岚市",
                "kind": "area",
                "latitude": 31.23,
                "longitude": 121.47,
            },
        ),
        (
            "organizations",
            {
                "organization_id": org,
                "name": name + "运营方",
                "kind": "service_provider",
                "place_id": place,
                "opening_hours": {"default": [[9, 18]]},
            },
        ),
    ] + extra_data
    write(
        "world-overlay.json",
        {
            "schema_id": "lifeworld.world-overlay",
            "engine_version": "lifeworld-v2.7",
            "overlay_id": "organization:" + app_id + "@1.0.0",
            "scope": "organization",
            "default_provenance": {
                "source_id": "author-fixture:" + app_id,
                "data_mode": "synthetic",
                "confidence": 1.0,
                "method": "explicit-development-fixture",
            },
            "operations": [
                {"operation": "add", "collection": collection, "data": row}
                for collection, row in data
            ],
        },
    )
    write(
        "fixture.json",
        {
            "schema_id": "lifeworld.author-fixture",
            "engine_version": "lifeworld-v2.7",
            "epoch": "2026-09-06T08:00:00+08:00",
            "seed": 47,
            "user": {"id": "zhang_min", "name": "张敏"},
            "base_packs": [],
            "overlays": ["world-overlay.json"],
            "processes": [],
            "apps": [
                {
                    "path": ".",
                    "binding": {
                        "mode": package["operating_model"],
                        "operator_ref": org
                        if package["operating_model"] != "local_personal"
                        else "",
                        "institution_refs": [],
                        "provider_scope": {},
                        "configuration": configuration,
                    },
                    "grants": permissions,
                    "initial_state": {},
                }
            ],
        },
    )
    source = Path(__file__).parent / "templates" / (archetype + ".html")
    (client / "index.html").write_text(source.read_text(), encoding="utf-8")
    (client / "brand.css").write_text(":root{--accent:#176c5d}\n", encoding="utf-8")
    (client / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="16" fill="#176c5d"/><path d="M18 34l9 9 20-23" fill="none" stroke="white" stroke-width="6"/></svg>\n'
    )
    (root / "README.md").write_text(
        f"# {name}\n\n作者起点（{archetype}），尚需业务调研和独立人工 UI 验收。\n\n- app.json：接口、权限、页面查询与业务绑定。\n- client/：产品前端与显式公共资产。\n- world-overlay.json：示例组织与共享资源。\n- fixture.json：明确的开发预览，不是正式 Task。\n\n预览与场景运行都使用真实领域 owner 和 Kernel。fixture 不配置 LLM Actor；完整 Task 与 Actor 交互需另做集成验收。\n",
        encoding="utf-8",
    )
    scaffold_scenarios(root, archetype)
    scaffold_browser_scenarios(root, archetype)
    return root


def scaffold_scenarios(root, archetype):
    root = Path(root)
    package = json.loads((root / "app.json").read_text())
    app_id = package["app_id"]

    def call(identifier, action, arguments, request=""):
        return {
            "kind": "call",
            "id": identifier,
            "operation": app_id + "." + action,
            "arguments": arguments,
            "request_id": request,
        }

    def assertion(actual, expected, because, operator="equals"):
        return {
            "kind": "assert",
            "actual": actual,
            "operator": operator,
            "expected": expected,
            "because": because,
        }

    if archetype == "information":
        steps = [
            call("observation", "today", {}),
            assertion(
                ref("results.observation.area"),
                package["display_name"] + "服务区",
                "默认查询必须绑定当前服务区",
            ),
            assertion(
                ref("results.observation.weather"),
                "clear",
                "此开发 fixture 的当前观测是晴天",
            ),
            call("missing", "today", {"area": "不存在的地区-作者验收"}),
            assertion(
                ref("results.missing"),
                "error",
                "不存在的地点必须给出错误，不能编造天气",
                "contains",
            ),
        ]
    elif archetype == "catalog":
        steps = [
            call("all", "browse", {}),
            assertion(
                ref("results.all.storefronts.0.offers"),
                1,
                "只显示绑定商家的在售商品",
                "length_equals",
            ),
            call("empty", "browse", {"query": "不应匹配任何商品-验收"}),
            assertion(
                ref("results.empty.storefronts.0.offers"),
                0,
                "搜索无匹配时必须返回空列表",
                "length_equals",
            ),
        ]
    elif archetype == "booking":
        arguments = {"start_at": "2026-09-07T10:00:00+08:00", "duration_minutes": 60}
        steps = [
            call("first", "book", arguments, "acceptance-booking"),
            assertion(
                ref("results.first.status"), "booked", "营业时间内有容量时预约成功"
            ),
            call("retry", "book", arguments, "acceptance-booking"),
            assertion(
                ref("results.retry.reservation_id"),
                ref("results.first.reservation_id"),
                "重复请求返回同一预约",
            ),
            call("conflict", "book", arguments, "acceptance-conflict"),
            assertion(
                ref("results.conflict"),
                "error",
                "同一时段容量已满，另一个请求不能占用",
                "contains",
            ),
            call("before", "appointments", {}),
            assertion(
                ref("results.before.reservations"),
                1,
                "冲突和重试不能生成额外预约",
                "length_equals",
            ),
            call(
                "cancelled",
                "cancel",
                {"reservation_id": ref("results.first.reservation_id")},
            ),
            assertion(
                ref("results.cancelled.status"), "cancelled", "取消由预约 owner 执行"
            ),
            call("rebook", "book", arguments),
            assertion(
                ref("results.rebook.status"), "booked", "取消释放时段后可以重新预约"
            ),
        ]
    else:
        steps = [
            call(
                "new",
                "register",
                {
                    "name": "居住证明",
                    "document_type": "proof_of_residence",
                    "summary": "有效的居住登记证明",
                },
            ),
            assertion(
                ref("results.new.status"),
                "uploaded",
                "登记通过材料 owner 创建可查询记录",
            ),
            call("list", "documents", {}),
            assertion(
                ref("results.list.documents"),
                {
                    "document_id": ref("results.new.document_id"),
                    "name": "居住证明",
                    "document_type": "proof_of_residence",
                    "valid": True,
                    "expires_at": "",
                },
                "材料列表应显示新记录及有效状态",
                "contains",
            ),
            call("invalid", "register", {"name": "缺少类型"}),
            assertion(
                ref("results.invalid.error_code"),
                "field_validation",
                "必填字段缺失必须在产品入口拒绝",
            ),
        ]
    value = {
        "schema_id": "lifeworld.author-scenarios",
        "fixture": "fixture.json",
        "cases": [
            {
                "id": archetype + "-lifecycle",
                "purpose": "检查真实数据读取、正常业务和可预期失败路径。",
                "steps": steps,
            }
        ],
    }
    (root / "scenarios.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    )


def scaffold_browser_scenarios(root, archetype):
    root = Path(root)
    package = json.loads((root / "app.json").read_text())
    app = package["app_id"]
    steps = [
        {"action": "asset", "path": f"/gui/assets/apps/{app}/brand.css", "status": 200},
        {
            "action": "asset",
            "path": f"/gui/assets/apps/{app}/index.html",
            "status": 404,
        },
    ]

    def fill(selector, value):
        steps.append({"action": "fill", "selector": selector, "value": value})

    def click(action):
        steps.append(
            {
                "action": "click",
                "selector": f'form[action="/gui/{app}/{action}"] button',
            }
        )

    def text(value):
        steps.append({"action": "text", "text": value})

    if archetype == "booking":
        fill("[name=start_at]", "2026-09-07T10:00")
        click("book")
        text("已预约")
        fill("[name=start_at]", "2026-09-07T10:00")
        click("book")
        text("该时段当前不可预约，请检查营业时间或选择其他时段。")
        steps.append(
            {
                "action": "value",
                "selector": "[name=start_at]",
                "value": "2026-09-07T10:00",
            }
        )
        click("cancel")
        text("已取消")
    elif archetype == "catalog":
        fill("[name=query]", "不存在的商品-验收")
        click("browse")
        text("暂无匹配商品，试试其他关键词。")
    elif archetype == "documents":
        fill("[name=name]", "浏览器验收证明")
        fill("[name=document_type]", "居住证明")
        click("register")
        text("浏览器验收证明")
    else:
        text(package["display_name"])
    steps.append({"action": "viewport", "width": 390, "height": 844})
    value = {
        "schema_id": "lifeworld.browser-scenarios",
        "cases": [{"id": app + "-journey", "path": f"/gui/{app}/", "steps": steps}],
    }
    (root / "browser-scenarios.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    )
