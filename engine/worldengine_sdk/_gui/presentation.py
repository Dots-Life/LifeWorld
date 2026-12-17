from __future__ import annotations

import re
from typing import Any

_ACTION_LABELS = {
    ("insurance", "appeal_claim"): "申请理赔复核",
    ("insurance", "search_products"): "挑选保险产品",
    ("shop", "search_products"): "搜索商品",
    ("medical", "book_appointment"): "预约挂号",
    ("grocery", "search_products"): "搜索生鲜商品",
    ("grocery", "get_product"): "查看商品详情",
    ("visa", "book_appointment"): "预约递交时间",
    ("home_service", "list_home_assets"): "查看住宅档案",
    ("home_service", "find_workers"): "查找上门服务人员",
    ("home_service", "report_issue"): "登记家庭问题",
    ("home_service", "book_visit"): "预约上门服务",
    ("home_service", "list_visits"): "查看上门预约",
    ("home_service", "list_contracts"): "查看服务合同",
    ("home_service", "track_materials"): "查看材料进度",
    ("supplydesk", "search_materials"): "搜索生产材料",
    ("supplydesk", "get_material"): "查看材料详情",
    ("supplydesk", "create_production_order"): "新建生产单",
    ("supplydesk", "list_work_orders"): "查看全部生产单",
    ("supplydesk", "track_work_order"): "跟踪生产进度",
    ("supplydesk", "check_supply_risks"): "查看供应风险",
    "book_hotel": "预订酒店",
    "get_hotel_detail": "查看酒店详情",
    "search_flights": "查询航班",
    "search_hotels": "搜索酒店",
    "get_note": "查看笔记",
    "post_review": "发布内容",
    "search_notes": "搜索笔记与攻略",
    "get_balance": "查看账户余额",
    "get_transactions": "查看交易流水",
    "pay": "付款",
    "call_taxi": "呼叫车辆",
    "estimate_fare": "预估车费",
    "get_menu": "查看菜单",
    "order_food": "提交订单",
    "list_orders": "查看外卖订单",
    "search_restaurants": "搜索附近餐厅",
    "get_local_weather": "查看当前位置天气",
    "check_area_weather": "查询地区天气",
    "get_travel_outlook": "查看出行建议",
    "order_groceries": "提交生鲜订单",
    "check_medication": "查询用药安全",
    "pay_bill": "缴纳医疗账单",
    "search_doctors": "查找医生",
    "check_qualification": "核验办事资格",
    "get_insurance_records": "查看医保记录",
    "get_policy": "查询政策",
    "buy": "立即购买",
    "get_product": "查看商品详情",
    "track_order": "查询订单进度",
    "quote_shipment": "估算寄件费用",
    "send_shipment": "提交寄件订单",
    "track_shipment": "查询寄件进度",
    "get_conditions": "查看天气与路况",
    "get_route": "规划路线",
    "get_map_overview": "打开城市地图",
    "get_departures": "查看附近发车",
    "start_navigation": "开始导航",
    "get_navigation": "查看导航进度",
    "cancel_navigation": "结束导航",
    "search_pois": "搜索地点",
    "apply": "申请投保",
    "get_product_detail": "查看保障详情",
    "health_disclosure_requirements": "查看健康告知",
    "my_policies": "查看我的保单",
    "submit_claim": "申请理赔",
    "submit_document": "补交理赔材料",
    "track": "查询办理进度",
    "check_completeness": "检查材料",
    "create_application": "新建签证申请",
    "get_application": "查看申请详情",
    "get_visa_policy": "查询签证政策",
    "list_appointment_slots": "查看可约时间",
    "submit": "确认递交申请",
    "submit_by_mail": "邮寄递交申请",
    "submit_supplement": "补交签证材料",
    "track_status": "查询签证进度",
    "upload_document": "添加申请材料",
    "accept_proposal": "选定报价",
    "cancel_request": "撤销报价邀请",
    "add_phase": "安排施工阶段",
    "approve_design": "审核设计方案",
    "complete_project": "发起竣工验收",
    "inspect_phase": "验收施工阶段",
    "request_proposal": "邀请公司报价",
    "sign_contract": "确认合同并签约",
    "track_request": "查询事项进度",
    "create_project": "新建装修项目",
    "get_contractor_detail": "查看公司详情",
    "get_project": "查看项目进度",
    "search_contractors": "寻找装修公司",
    "search_materials": "选购建材家具",
    "get_document": "查看文件详情",
    "list_documents": "浏览文件",
    "search": "搜索文件",
    "upload": "归档新文件",
    "compare_fabrics": "对比面料",
    "confirm_color": "确认色号",
    "get_fabric_detail": "查看面料详情",
    "list_categories": "浏览面料品类",
    "list_swatches": "查看寄样记录",
    "request_swatch": "申请寄样",
    "search_fabrics": "搜索面料",
    "track_swatch": "查询寄样进度",
    "book_sample": "预约打版",
    "confirm_fabric": "确认生产面料",
    "get_factory_detail": "查看工厂详情",
    "get_quote": "查看报价",
    "list_requests": "查看询价与打版单",
    "request_quote": "发起询价",
    "search_factories": "寻找工厂",
    "track_sample": "查询打版进度",
    "book_shoot": "预约拍摄",
    "check_availability": "查询档期",
    "confirm_usage_scope": "确认肖像授权",
    "get_booking": "查看预约详情",
    "list_bookings": "查看拍摄预约",
    "quote_shoot": "估算拍摄费用",
    "search_crew": "寻找拍摄人员",
    "search_models": "寻找模特",
    "search_photographers": "寻找摄影师",
    "search_venues": "寻找拍摄场地",
}

_FIELD_LABELS = {
    "approved": "是否通过设计",
    "amount": "金额",
    "application_id": "申请编号",
    "area": "区域",
    "area_sqm": "房屋面积（平方米）",
    "bill_id": "账单编号",
    "budget": "预算",
    "capability": "能力要求",
    "category": "类别",
    "checkin": "入住日期",
    "city": "城市",
    "color": "色号",
    "content": "正文",
    "content_summary": "内容摘要",
    "contractor_id": "公司编号",
    "country": "国家或地区",
    "coverage": "保障额度",
    "crew_ids": "其他人员编号",
    "cuisine": "菜系",
    "date": "日期",
    "deliver_to": "配送地址",
    "department": "科室",
    "description": "情况说明",
    "dest": "目的地",
    "destination": "目的地",
    "doc_id": "文件编号",
    "doc_name": "文件名称",
    "doc_type": "文件类型",
    "doctor_id": "医生编号",
    "fabric_id": "面料编号",
    "fabric_ids": "面料编号",
    "factory_id": "工厂编号",
    "hours": "拍摄时长（小时）",
    "hotel_id": "酒店编号",
    "items": "菜品与数量",
    "asset_id": "住宅或设备",
    "worker_id": "服务师傅",
    "skill": "所需服务",
    "issue": "问题描述",
    "severity": "当前状况",
    "service_type": "服务类型",
    "duration_hours": "预计服务时长（小时）",
    "keyword": "关键词",
    "kind": "类型",
    "limit": "显示数量",
    "looks": "造型数量",
    "material": "材质",
    "max_day_rate": "最高日薪",
    "max_moq": "最大起订量",
    "max_price": "最高单价",
    "medication": "药品名称",
    "merchant": "收款方",
    "model_ids": "模特编号",
    "name": "文件名称",
    "nights": "入住晚数",
    "note": "补充说明",
    "notes": "备注",
    "origin": "出发地",
    "documents": "内装材料清单",
    "insured_value": "保价金额",
    "service": "寄送服务",
    "weight_kg": "重量（千克）",
    "offer_id": "材料",
    "organization_ref": "生产机构",
    "product_name": "生产项目名称",
    "quantity": "材料数量",
    "work_order_id": "生产单",
    "phase_name": "施工阶段",
    "passed": "验收是否通过",
    "photographer_id": "摄影师编号",
    "policy_id": "保单编号",
    "post_id": "笔记编号",
    "product_id": "产品编号",
    "project_id": "项目编号",
    "purpose": "出行目的",
    "qty": "数量",
    "query": "搜索内容",
    "rating": "评分",
    "reason": "申诉理由",
    "ref": "业务编号",
    "resource_id": "资源编号",
    "restaurant_id": "餐厅编号",
    "store_id": "配送门店",
    "mode": "出行方式",
    "place": "地点",
    "journey_id": "导航记录",
    "rooms": "房间数量",
    "scope": "授权范围",
    "slot_id": "预约时段",
    "specialty": "服务类型",
    "style": "风格",
    "styles": "款式方向",
    "tags": "标签",
    "topic": "主题",
    "travel_dates": "出行日期",
    "travelers": "出行人",
    "venue_id": "场地编号",
    "when": "就诊时间",
}

_CATALOG_LABELS = {
    "applications": "我的申请",
    "appointments": "预约记录",
    "bills": "待处理账单",
    "claims": "理赔记录",
    "contractors": "装修公司",
    "crew": "拍摄人员",
    "doctors": "医生",
    "documents": "我的文件",
    "factories": "合作工厂",
    "fabrics": "面料",
    "flights": "航班",
    "hotels": "酒店",
    "models": "模特",
    "orders": "我的订单",
    "policies": "我的保障",
    "products": "产品",
    "projects": "我的项目",
    "restaurants": "附近餐厅",
    "venues": "拍摄场地",
}

_PRIVATE_FIELDS = frozenset(
    {
        "credibility_score",
        "is_internal",
        "resolve_at_sec",
        "submitted_at_sec",
        "trap_note",
        "world_time",
    }
)


_RESULT_LABELS = {
    **_FIELD_LABELS,
    "balance": "账户余额",
    "bank_balance": "活期余额",
    "credit_available": "可用信用额度",
    "expected_by": "预计完成时间",
    "how_to_reply": "下一步",
    "hint": "提示",
    "insurance_quota_remaining": "剩余保障额度",
    "message": "提示",
    "method": "支付方式",
    "missing": "仍需补充",
    "order_id": "订单编号",
    "policy_id": "保单编号",
    "ref": "业务编号",
    "results": "查询结果",
    "state": "当前进度",
    "status": "当前状态",
    "transactions": "交易记录",
}


def action_title(app_id: str, method: str, description: str) -> str:
    return _ACTION_LABELS.get(
        (app_id, method),
        _ACTION_LABELS.get(method, _first_sentence(description) or "继续办理"),
    )


def action_description(description: str) -> str:
    text = re.sub(r"\s+", " ", description).strip()
    text = re.sub(r"可用\s+[\w-]+\s+--[^，。；]*", "可稍后在记录中查询", text)
    text = re.sub(r"之后可用[^，。；]*查询", "之后可在记录中查询", text)
    return text


def action_button(method: str) -> str:
    if method.startswith(("search_", "get_", "list_", "check_", "track_", "estimate_")):
        return "查询"
    if method.startswith(("book_", "create_", "request_", "submit_", "upload_")):
        return "确认提交"
    if method in {"accept_proposal", "approve_design", "inspect_phase"}:
        return "确认选择"
    if method in {"complete_project", "sign_contract"}:
        return "确认办理"
    if method in {"apply", "buy", "pay", "pay_bill", "order_food", "call_taxi"}:
        return "确认"
    return "保存"


def field_label(name: str) -> str:
    return _FIELD_LABELS.get(name, name.replace("_", " "))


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
        return "每行填写一项，例如：DISH-001 × 2"
    if name in {"fabric_ids", "model_ids", "crew_ids", "styles", "tags"}:
        return "多个编号或条目请用逗号分隔"
    return ""


def catalog_label(name: str) -> str:
    return _CATALOG_LABELS.get(name, "相关记录")


def is_public_field(name: str) -> bool:
    return not name.startswith("_") and name not in _PRIVATE_FIELDS


def result_rows(result: Any) -> tuple[str, str, list[dict[str, str]]]:
    if isinstance(result, dict):
        error = result.get("error")
        title = "未能完成" if error else "办理完成"
        tone = "error" if error else "success"
        rows: list[dict[str, str]] = []
        for key, value in result.items():
            if not is_public_field(str(key)):
                continue
            rows.append(
                {
                    "label": _RESULT_LABELS.get(key, field_label(key)),
                    "value": _display_value(value),
                }
            )
        return title, tone, rows
    return "办理完成", "success", [{"label": "结果", "value": _display_value(result)}]


def _display_value(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, dict):
        return "；".join(
            f"{_RESULT_LABELS.get(str(key), field_label(str(key)))}：{_display_value(item)}"
            for key, item in value.items()
            if is_public_field(str(key))
        )
    if isinstance(value, list):
        return "\n".join(_display_value(item) for item in value) or "暂无"
    return str(value)


def _first_sentence(value: str) -> str:
    return re.split(r"[。；]", value, maxsplit=1)[0].strip()
