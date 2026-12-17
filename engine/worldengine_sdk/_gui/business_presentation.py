from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .presentation import (
    _ACTION_LABELS,
    _FIELD_LABELS,
    _PRIVATE_FIELDS,
    action_button,
)


@dataclass(frozen=True)
class CatalogSpec:
    title_fields: tuple[str, ...]
    subtitle_fields: tuple[str, ...] = ()
    fact_fields: tuple[str, ...] = ()
    reference_field: str | None = None


_FORM_LABELS = {
    **_FIELD_LABELS,
    "cost": "本阶段费用",
    "method": "付款方式",
    "order_id": "订单编号",
    "role": "人员类型",
}

_FORM_LABEL_OVERRIDES = {
    ("factory", "book_sample", "styles"): "打版款数",
    ("medical", "pay_bill", "method"): "付款方式",
    ("visa", "submit_by_mail", "shipment_order_id"): "材料寄件单号",
}

_DISPLAY_LABELS = {
    **_FORM_LABELS,
    "agency": "经纪公司",
    "airline": "航空公司",
    "aqi": "空气质量指数",
    "annual_premium": "年保费",
    "appointment_at": "预约时间",
    "assignment_status": "人员确认",
    "available": "可预约",
    "budget_remaining": "剩余预算",
    "balance": "账户余额",
    "bank_balance": "活期余额",
    "booked_dates": "已约日期",
    "capacity": "容纳人数",
    "certifications": "资质认证",
    "destination_congestion": "目的地路况",
    "destination_weather": "目的地天气",
    "duration_min": "预计用时",
    "forecast_generated_at": "估时更新时间",
    "composition": "成分",
    "congestion": "道路状况",
    "credit_available": "可用信用额度",
    "day_rate": "日费用",
    "depart": "出发时间",
    "deposit_paid": "已付首期款",
    "depart_hour": "出发时段",
    "distance_km": "行程距离",
    "document_count": "材料件数",
    "estimated_transit_min": "预计运输时长",
    "fulfillment_mode": "配送方式",
    "insurance_fee": "保价费用",
    "service_fee": "寄送费用",
    "service_name": "服务名称",
    "shipment_type": "寄件类型",
    "total_fee": "费用合计",
    "hourly_rate": "服务单价（元/小时）",
    "effective_hourly_rate": "补贴后单价（元/小时）",
    "duration_hours": "服务时长（小时）",
    "currency": "币种",
    "discontinued_colors": "停产色",
    "est_delivery_min": "预计送达",
    "effective_from": "生效时间",
    "effective_until": "有效期至",
    "eta_min": "预计送达",
    "eta_range_min": "预计送达区间",
    "end_at": "预计结束",
    "expected_by": "预计完成时间",
    "expected_start_at": "预计上门",
    "forecast_updated_at": "预计更新时间",
    "error": "原因",
    "features": "保障特点",
    "fare": "预估车费",
    "half_day_rate": "半日费用",
    "height_cm": "身高",
    "hint": "下一步",
    "hospital": "机构",
    "jurisdiction": "适用范围",
    "matched_skill": "匹配服务",
    "kind": "政策事项",
    "merchant_name": "商家",
    "organization_name": "服务机构",
    "organization_ref": "服务机构",
    "skills": "服务技能",
    "delay_minutes": "预计延迟",
    "condition": "当前状况",
    "milestones": "服务阶段",
    "delay_count": "延期次数",
    "service_status": "服务进度",
    "service_type": "服务类型",
    "lead_time_days": "交付周期",
    "market": "市场",
    "menu": "在售菜单",
    "message": "提示",
    "min_cut_meters": "最低裁剪量",
    "missing": "仍需补充",
    "monthly_capacity": "月产能",
    "moq_meters": "起订量",
    "moq_per_style": "单款起订量",
    "needs_permit": "需要许可",
    "next_step": "下一步",
    "orders": "订单",
    "paid": "支付状态",
    "past_clients": "合作客户",
    "payment_terms": "付款条件",
    "reservation_id": "预约编号",
    "quoted_total": "报价总额",
    "photo_note": "房型说明",
    "portfolio_note": "作品说明",
    "price_level": "价格水平",
    "price_per_meter": "每米价格",
    "product_name": "保障名称",
    "provider": "承保机构",
    "provider_ref": "供应方",
    "available_quantity": "可用数量",
    "incidents": "供应事件",
    "qty_tiers": "数量阶梯",
    "results": "查询结果",
    "room_type": "房型",
    "sample_days": "打版周期",
    "sample_fee": "打版费用",
    "scope": "授权范围",
    "source": "来源",
    "source_name": "发布单位",
    "season": "季节",
    "updated_at": "观测更新时间",
    "version": "政策版本",
    "specialties": "擅长品类",
    "traffic_level": "交通等级",
    "start_date": "生效日期",
    "start_at": "预约时间",
    "state": "当前进度",
    "status": "当前状态",
    "spent": "已支出",
    "stock_meters": "现货数量",
    "supplier": "供应商",
    "swatch_days": "寄样时间",
    "swatch_fee": "寄样费用",
    "temperature_c": "当前温度",
    "weather": "天气状况",
    "advice": "出行建议",
    "mode": "出行方式",
    "pm25": "PM2.5",
    "place": "当前位置",
    "policy_name": "政策名称",
    "price": "价格",
    "policy": "政策内容",
    "eligible": "适用对象",
    "subsidy_rate": "补贴比例",
    "requires": "申请材料",
    "service_window": "服务时段",
    "priority": "优先安排",
    "min_balance": "资金证明门槛",
    "unit": "规格",
    "store_name": "配送门店",
    "time": "时间",
    "total": "合计",
    "travel_dates": "出行日期",
    "unit_prices": "单价",
    "venue_kind": "场地类型",
    "width_cm": "幅宽",
    "weight_gsm": "克重",
    "workers": "服务人员",
}

_CATALOG_LABELS = {
    "applications": "我的申请",
    "appointments": "预约记录",
    "assets": "服务对象与住宅档案",
    "workers": "可预约师傅",
    "visits": "上门预约",
    "contracts": "服务合同",
    "work_orders": "材料进度",
    "materials": "生产材料",
    "bills": "待处理账单",
    "claims": "理赔记录",
    "contractors": "装修公司",
    "crew": "拍摄人员",
    "doctors": "医生",
    "documents": "文件",
    "factories": "合作工厂",
    "fabrics": "面料",
    "flights": "航班",
    "hotels": "酒店",
    "models": "模特",
    "orders": "订单",
    "shipments": "寄件记录",
    "policies": "我的保障",
    "products": "产品",
    "projects": "我的项目",
    "restaurants": "附近餐厅",
    "stores": "附近门店",
    "venues": "拍摄场地",
}

_CATALOG_SPECS = {
    ("travel", "hotels"): CatalogSpec(
        ("name",), ("city", "area"), ("rating", "room_type")
    ),
    ("travel", "flights"): CatalogSpec(
        ("airline",), (), ("origin", "dest", "depart", "depart_hour")
    ),
    ("visa", "applications"): CatalogSpec(
        ("destination",), ("purpose",), ("status", "travel_dates"), "application_id"
    ),
    ("visa", "appointments"): CatalogSpec(
        ("city", "date"), (), ("time", "available"), "slot_id"
    ),
    ("visa", "documents"): CatalogSpec(
        ("doc_name", "name"), ("doc_type",), ("status", "at")
    ),
    ("insurance", "products"): CatalogSpec(
        ("name",),
        ("provider", "category"),
        ("annual_premium", "coverage", "features"),
    ),
    ("insurance", "policies"): CatalogSpec(
        ("product_name",), (), ("status", "start_date", "coverage"), "policy_id"
    ),
    ("insurance", "claims"): CatalogSpec(
        ("description", "status"), (), ("amount", "expected_by"), "ref"
    ),
    ("shop", "products"): CatalogSpec(
        ("name",), ("category", "area"), ("price",), "product_id"
    ),
    ("shop", "orders"): CatalogSpec(
        ("product_name", "merchant"), (), ("status", "qty", "expected_by"), "order_id"
    ),
    ("food", "restaurants"): CatalogSpec(
        ("name",), ("cuisine", "area"), ("rating",), "restaurant_id"
    ),
    ("food", "orders"): CatalogSpec(
        ("merchant_name",), (), ("status", "eta_min", "total"), "order_id"
    ),
    ("grocery", "products"): CatalogSpec(
        ("name",), ("category", "unit"), ("price", "available"), "product_id"
    ),
    ("grocery", "orders"): CatalogSpec(
        ("store_name",), (), ("status", "eta_min", "total"), "order_id"
    ),
    ("parcel", "shipments"): CatalogSpec(
        ("origin", "destination"), ("service",), ("status", "total_fee"), "order_id"
    ),
    ("medical", "doctors"): CatalogSpec(
        ("name",), ("hospital", "department"), ("rating",)
    ),
    ("medical", "bills"): CatalogSpec(("hospital",), (), ("amount", "paid"), "bill_id"),
    ("home_service", "assets"): CatalogSpec(("name",), ("kind",), ("condition",)),
    ("home_service", "workers"): CatalogSpec(
        ("name",),
        ("organization_name",),
        (
            "skills",
            "delay_minutes",
            "hourly_rate",
            "subsidy_rate",
            "effective_hourly_rate",
        ),
    ),
    ("home_service", "visits"): CatalogSpec(
        ("title", "service_type"),
        (),
        (
            "service_status",
            "start_at",
            "expected_start_at",
            "delay_count",
            "assignment_status",
            "duration_hours",
            "hourly_rate",
            "subsidy_rate",
            "total_fee",
        ),
    ),
    ("home_service", "contracts"): CatalogSpec(
        ("title",), ("kind",), ("status", "milestones"), "contract_id"
    ),
    ("home_service", "work_orders"): CatalogSpec(
        ("product_name",),
        ("organization_ref",),
        ("status", "delay_count"),
        "work_order_id",
    ),
    ("supplydesk", "materials"): CatalogSpec(
        ("name",), ("provider_ref", "area"), ("price", "available"), "offer_id"
    ),
    ("supplydesk", "work_orders"): CatalogSpec(
        ("product_name",),
        ("organization_ref",),
        ("status", "delay_count"),
        "work_order_id",
    ),
    ("reno", "contractors"): CatalogSpec(
        ("name",), ("specialty",), ("rating", "price_level")
    ),
    ("reno", "projects"): CatalogSpec(
        ("style", "name"),
        ("rooms",),
        ("status", "area_sqm", "budget", "spent"),
        "project_id",
    ),
    ("docs", "documents"): CatalogSpec(
        ("name",), ("doc_type",), ("content_summary", "tags", "at"), "doc_id"
    ),
    ("fabric", "fabrics"): CatalogSpec(
        ("name",),
        ("category", "composition"),
        (
            "price_per_meter",
            "moq_meters",
            "lead_time_days",
            "supplier",
            "origin",
            "colors",
        ),
    ),
    ("factory", "factories"): CatalogSpec(
        ("name",),
        ("city",),
        ("specialties", "moq_per_style", "lead_time_days", "rating", "certifications"),
    ),
    ("studio", "models"): CatalogSpec(
        ("name",),
        ("style", "agency"),
        ("height_cm", "day_rate", "rating", "booked_dates"),
    ),
    ("studio", "crew"): CatalogSpec(
        ("name",), ("role", "style"), ("day_rate", "rating", "booked_dates")
    ),
    ("studio", "venues"): CatalogSpec(
        ("name",),
        ("venue_kind", "area"),
        ("day_rate", "capacity", "rating", "booked_dates", "needs_permit"),
    ),
}

_TECHNICAL_RESULT_FIELDS = {
    "asset_id",
    "contractor_id",
    "current_place_id",
    "destination_place_id",
    "doctor_id",
    "fabric_id",
    "factory_id",
    "fulfillment_id",
    "hotel_id",
    "merchant_place_id",
    "merchant_ref",
    "post_id",
    "product_id",
    "resource_id",
    "restaurant_id",
    "resolve_at_sec",
    "submitted_at_sec",
    "worker_id",
    "world_time",
}

_TIME_FIELDS = {
    "actual_completed_at",
    "actual_started_at",
    "appointment_at",
    "at",
    "created_at",
    "datetime",
    "depart",
    "end_at",
    "expected_by",
    "expected_start_at",
    "forecast_updated_at",
    "resolve_at",
    "forecast_generated_at",
    "resume_at",
    "start_at",
    "submitted_at",
    "updated_at",
}

_MONEY_FIELDS = {
    "amount",
    "annual_premium",
    "balance",
    "bank_balance",
    "budget",
    "cost",
    "coverage",
    "fare",
    "credit_available",
    "day_rate",
    "half_day_rate",
    "max_day_rate",
    "max_price",
    "price_per_meter",
    "sample_fee",
    "swatch_fee",
    "total",
}

_STATUS_LABELS = {
    "needs_follow_up": "需继续跟进",
    "care_plan": "照护档案",
    "accepted": "已接受",
    "assigned": "服务人员已确认",
    "awaiting_courier": "等待配送员接单",
    "awaiting_merchant": "等待商家接单",
    "queued": "已受理，排队等待处理",
    "blocked": "暂时暂停，等待恢复",
    "courier_to_merchant": "配送员正在到店",
    "delayed": "预计延迟",
    "in_transit": "配送中",
    "placed": "已下单",
    "preparing": "商家备货中",
    "released": "服务已结束",
    "scheduled": "已预约，等待上门",
    "appeal_in_progress": "申诉复核中",
    "appeal_upheld": "申诉部分支持",
    "approved": "已通过",
    "approved_with_exclusion": "除外承保",
    "appointment_booked": "已预约",
    "awaiting_inspection": "待验收",
    "clear": "晴朗",
    "awaiting_signature": "待签约",
    "booked": "已预约",
    "complete": "已完成",
    "completed": "已完成",
    "cancelled": "已撤销",
    "completion_inspection": "竣工验收中",
    "confirmed": "已确认",
    "contract_pending": "待确认合同",
    "created": "已创建",
    "declined": "未通过",
    "delivered": "已送达",
    "design_in_progress": "设计深化中",
    "design_ready": "设计方案已完成",
    "failed": "未完成",
    "false": "否",
    "fog": "有雾",
    "in_progress": "处理中",
    "heat": "高温",
    "issued": "已签发",
    "materials_returned": "材料退回",
    "noop": "暂无待处理事项",
    "ok": "正常",
    "ordered": "已下单",
    "paid": "已支付",
    "pending": "待处理",
    "pending_underwriting": "核保中",
    "phase_completed": "阶段已验收",
    "planning": "方案筹备",
    "posted": "已发布",
    "processed": "已处理",
    "proposal_ready": "报价已返回",
    "proposal_requested": "等待报价",
    "quoted_small_order": "小单报价已返回",
    "ready_for_construction": "待安排施工",
    "ready_for_review": "待审核",
    "rejected": "未通过",
    "returned_at_counter": "已退回柜台",
    "revision_requested": "修改中",
    "rain": "有雨",
    "rework_in_progress": "整改中",
    "riding": "行程中",
    "sample_ready": "样衣已完成",
    "settled": "已结算",
    "settled_partial": "部分结算",
    "shipped": "运输中",
    "snow": "降雪",
    "storm": "强对流",
    "submitted": "已提交",
    "swatch_arrived": "色卡已送达",
    "true": "是",
    "unpaid": "待支付",
    "uploaded": "已上传",
    "wind": "大风",
}


_MAP_MODES = (
    {"value": "car", "label": "驾车"},
    {"value": "walk", "label": "步行"},
    {"value": "bicycle", "label": "骑行"},
    {"value": "ebike", "label": "电动自行车"},
    {"value": "transit", "label": "公共交通"},
)

_STATIC_CHOICES = {
    ("medical", "pay_bill", "method"): (
        {"value": "insurance", "label": "医保结算"},
        {"value": "bank", "label": "银行卡支付"},
    ),
    ("maps", "get_route", "mode"): _MAP_MODES,
    ("maps", "start_navigation", "mode"): _MAP_MODES[:-1],
}


def action_title(app_id: str, method: str) -> str:
    value = _ACTION_LABELS.get((app_id, method), _ACTION_LABELS.get(method))
    if value is None:
        raise ValueError(f"GUI action has no presentation title: {app_id}.{method}")
    return value


def action_description(title: str, *, has_fields: bool) -> str:
    if has_fields:
        return f"填写必要信息后办理{title}"
    return f"查看{title}的最新信息"


def form_label(app_id: str, method: str, name: str) -> str:
    value = _FORM_LABEL_OVERRIDES.get((app_id, method, name), _FORM_LABELS.get(name))
    if value is None:
        raise ValueError(
            f"GUI field has no presentation label: {app_id}.{method}.{name}"
        )
    if name.endswith("_id") and value.endswith("编号"):
        return value.removesuffix("编号")
    return value


def field_input_type(name: str, schema_type: str) -> str:
    if name in {"checkin", "date"}:
        return "date"
    if name == "when":
        return "datetime-local"
    if schema_type in {"integer", "number"}:
        return "number"
    return "text"


def field_placeholder(name: str) -> str:
    if name == "items":
        return "每行填写一种菜品，例如：招牌面 × 2"
    if name in {"fabric_ids", "model_ids", "crew_ids", "tags"}:
        return "可选择多项，或用逗号分隔填写"
    if name in {"description", "content", "content_summary", "note", "notes"}:
        return "请填写必要说明"
    return ""


def static_choices(app_id: str, method: str, name: str) -> tuple[dict[str, str], ...]:
    return _STATIC_CHOICES.get((app_id, method, name), ())


def catalog_label(name: str) -> str:
    value = _CATALOG_LABELS.get(name)
    if value is None:
        raise ValueError(f"GUI catalog has no presentation label: {name}")
    return value


def catalog_card(
    app_id: str,
    collection: str,
    record: dict[str, Any],
    *,
    timezone_name: str,
) -> dict[str, Any] | None:
    if record.get("is_internal", False):
        return None
    spec = _CATALOG_SPECS.get((app_id, collection))
    if spec is None:
        raise ValueError(f"GUI catalog has no card contract: {app_id}.{collection}")
    title = _first_display(record, spec.title_fields, timezone_name)
    if not title:
        return None
    subtitle = "，".join(
        value
        for key in spec.subtitle_fields
        if (
            value := display_value(
                record.get(key), key=key, timezone_name=timezone_name
            )
        )
    )
    facts = [
        {"label": _DISPLAY_LABELS[key], "value": value}
        for key in spec.fact_fields
        if key in _DISPLAY_LABELS
        and (
            value := display_value(
                record.get(key), key=key, timezone_name=timezone_name
            )
        )
    ]
    reference = None
    if spec.reference_field and record.get(spec.reference_field):
        reference = {
            "label": _DISPLAY_LABELS.get(spec.reference_field, "业务编号"),
            "value": str(record[spec.reference_field]),
        }
    return {
        "title": title,
        "subtitle": subtitle,
        "facts": facts,
        "reference": reference,
    }


def result_rows(
    result: Any, *, timezone_name: str
) -> tuple[str, str, list[dict[str, str]]]:
    if not isinstance(result, dict):
        return (
            "办理完成",
            "success",
            [
                {
                    "label": "结果",
                    "value": display_value(result, timezone_name=timezone_name)
                    or "已完成",
                }
            ],
        )
    error = result.get("error")
    title = "未能完成" if error else "办理完成"
    tone = "error" if error else "success"
    rows = []
    for key, value in result.items():
        key = str(key)
        if (
            key in _PRIVATE_FIELDS
            or key in _TECHNICAL_RESULT_FIELDS
            or key.startswith("_")
        ):
            continue
        label = _DISPLAY_LABELS.get(key)
        if label is None:
            continue
        rendered = display_value(value, key=key, timezone_name=timezone_name)
        if rendered:
            rows.append({"label": label, "value": rendered})
    if not rows:
        rows.append({"label": "状态", "value": "操作已处理"})
    return title, tone, rows


def display_value(
    value: Any,
    *,
    key: str | None = None,
    timezone_name: str,
) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if key == "menu" and isinstance(value, (list, tuple)):
        lines = []
        for item in value:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("item") or "").strip()
            if not name:
                continue
            details = []
            price = item.get("price")
            if price is not None:
                try:
                    details.append(f"¥ {float(price):,.2f}")
                except (TypeError, ValueError):
                    details.append(str(price))
            available = item.get("available")
            if available is not None:
                details.append("可售" if available else "暂停售罄")
            category = str(item.get("category", "")).strip()
            if category:
                details.append(category)
            lines.append("，".join([name, *details]))
        return "\n".join(lines)
    if isinstance(value, dict):
        parts = []
        for child_key, child_value in value.items():
            child_key = str(child_key)
            if (
                child_key in _PRIVATE_FIELDS
                or child_key in _TECHNICAL_RESULT_FIELDS
                or child_key.startswith("_")
            ):
                continue
            label = _DISPLAY_LABELS.get(child_key)
            if label is None:
                continue
            rendered = display_value(
                child_value, key=child_key, timezone_name=timezone_name
            )
            if rendered:
                parts.append(f"{label}：{rendered}")
        return "；".join(parts)
    if key == "eta_range_min" and isinstance(value, (list, tuple)):
        bounds = [str(item) for item in value if item is not None]
        if len(bounds) >= 2:
            return f"约 {bounds[0]}–{bounds[1]} 分钟"
        if bounds:
            return f"约 {bounds[0]} 分钟"
        return ""
    if isinstance(value, (list, tuple, set)):
        rendered = [
            display_value(item, key=key, timezone_name=timezone_name) for item in value
        ]
        return "\n".join(item for item in rendered if item)
    text = _sanitize_text(str(value).strip())
    if not text:
        return ""
    if key in _TIME_FIELDS:
        return format_business_time(text, timezone_name=timezone_name)
    if key == "duration_min":
        return f"约 {text} 分钟"
    if key == "temperature_c":
        return f"{text} °C"
    if key == "version":
        return f"第 {text} 版"
    if key == "jurisdiction":
        return {"hailan": "海岚市", "cn": "全国", "*": "通用"}.get(text, text)
    if key in _MONEY_FIELDS:
        try:
            return f"¥ {float(text):,.2f}"
        except ValueError:
            return text
    if key in {"eta_min", "est_delivery_min"}:
        return f"约 {text} 分钟"
    if key == "distance_km":
        return f"约 {text} 公里"
    if key in {"lead_time_days", "sample_days", "swatch_days"}:
        return f"约 {text} 天"
    return _STATUS_LABELS.get(text.lower(), text)


def format_business_time(value: str, *, timezone_name: str) -> str:
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        moment = datetime.fromisoformat(text)
        return f"{moment.year}年{moment.month}月{moment.day}日"
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        timezone = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone)
    return f"{moment.year}年{moment.month}月{moment.day}日 {moment:%H:%M}"


def _first_display(
    record: dict[str, Any], fields: tuple[str, ...], timezone_name: str
) -> str:
    for key in fields:
        value = display_value(record.get(key), key=key, timezone_name=timezone_name)
        if value:
            return value
    return ""


def _sanitize_text(value: str) -> str:
    commands = (
        "lxq|andun|kangyo|dxbank|youxuan|xiaoji|xunlu|qiantong|shimin|"
        "zaojia|wdgj|jida|youxiang|buyi|yungong|guangying"
    )
    value = re.sub(
        rf"(?:{commands})\s+[a-z][a-z0-9-]*(?:\s+--[a-z0-9-]+(?:\s+[^，。；\n]+)?)?",
        "请返回应用继续办理",
        value,
        flags=re.IGNORECASE,
    )
    lowered = value.lower()
    if lowered in {"worker_unavailable", "slot_unavailable"}:
        return "所选服务或时段当前不可用，请返回后重新选择"
    if lowered in {"unknown_place", "invalid_location"}:
        return "未找到该地点，请从应用提供的地点中重新选择"
    if lowered.endswith("_unavailable"):
        return "该服务当前不可用，请稍后重试或重新选择"
    if re.search(
        r"\b(?:not found|no .+ ref|unknown (?:tool|record|request)|does not exist)\b",
        lowered,
    ):
        return "未找到相关记录，请返回列表重新选择"
    if re.search(
        r"\b(?:invalid|required|must be|unexpected keyword|missing)\b", lowered
    ):
        return "填写内容不完整或格式不正确，请检查后重试"
    if re.search(r"\b(?:insufficient|exceed|over budget)\b", lowered):
        return "当前余额、额度或预算不足"
    return re.sub(r"\s+", " ", value).strip()


__all__ = [
    "action_button",
    "action_description",
    "action_title",
    "catalog_card",
    "catalog_label",
    "display_value",
    "field_input_type",
    "field_placeholder",
    "form_label",
    "format_business_time",
    "result_rows",
    "static_choices",
]
