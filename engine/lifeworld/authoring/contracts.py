"""Engine-owned, published author capabilities (not an arbitrary kernel proxy).

An unpublished kernel operation is internal. Packages cannot invent its schema.
Domain owners still enforce ownership, availability and lifecycle invariants.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from functools import lru_cache

from ..core.dispatch_contracts import RESOURCE_INPUTS as DISPATCH_RESOURCE_INPUTS
from .civic_contracts import RESOURCE_INPUTS as CIVIC_RESOURCE_INPUTS
from .development_contracts import RESOURCE_INPUTS as DEVELOPMENT_RESOURCE_INPUTS
from .interruption_contracts import RESOURCE_INPUTS as INTERRUPTION_RESOURCE_INPUTS
from .journey_contracts import RESOURCE_INPUTS as JOURNEY_RESOURCE_INPUTS
from .notification_contracts import RESOURCE_INPUTS as NOTIFICATION_RESOURCE_INPUTS
from .schema import (
    AuthoringError,
    nullable,
    validate_schema,
    validate_value,
)
from .schema import (
    array_schema as arr,
)
from .schema import (
    object_schema as obj,
)

S = {"type": "string"}
ID = {"type": "string", "minLength": 1}
N = {"type": "number"}
INTEGER = {"type": "integer"}
B = {"type": "boolean"}
META = obj({}, extra=True)
TIME = {"type": "integer", "minimum": 0, "unit": "world_second"}


def record(fields, required=None):
    return obj(fields, fields if required is None else required)


def strings(*names):
    return {name: S for name in names}


@dataclass(frozen=True)
class CapabilityContract:
    capability: str
    kind: str
    owner: str
    description: str
    input_schema: dict
    output_schema: dict
    errors: tuple[str, ...] = ()
    resource: str = "Declared resource scope; the domain owner additionally validates record ownership."

    def __post_init__(self):
        if self.kind not in {"query", "command"} or not self.owner:
            raise ValueError("capability must declare kind and owner")
        validate_schema(self.input_schema, path=self.capability + "/input")
        validate_schema(self.output_schema, path=self.capability + "/output")

    def as_dict(self):
        return {
            **asdict(self),
            "resource_inputs": [
                {"field": field, "prefix": prefix}
                for field, prefix in RESOURCE_INPUTS.get(self.capability, ())
            ],
        }

    def validate_input(self, value):
        validate_value(value, self.input_schema, path=self.capability + "/input")

    def validate_output(self, value):
        validate_value(value, self.output_schema, path=self.capability + "/output")


RESOURCE_INPUTS = {
    "simulation.signal.read": (("factor", "macro:"),),
    **{
        name: (("ref", "async:"),)
        for name in (
            "async.request.submit",
            "async.request.respond",
            "async.request.cancel",
            "async.request.read",
        )
    },
    "organization.storefront.read": (("storefront_id", "storefront:"),),
    "spatial.place.read": (("place_id", "place:"),),
    "spatial.distance.read": (("origin", ""), ("destination", "")),
    "weather.observation.read": (("area", ""),),
    "catalog.offer.read": (("offer_id", "offer:"),),
    "catalog.product.read": (("product_id", "product:"),),
    "catalog.sku.read": (("sku_id", "sku:"),),
    "inventory.item.read": (("item_id", "inventory:"),),
    "resource.account.read": (("resource_id", "resource:"),),
    "resource.retire": (("resource_id", "resource:"),),
    "inventory.restock": (("entity_id", ""),),
    "capacity.read": (("resource_id", ""),),
    "capacity.reserve": (("resource_id", ""),),
    "capacity.request": (("resource_id", ""),),
    "service.work.schedule": (("worker_id", "worker:"), ("asset_id", "asset:")),
    "service.work.check": (("worker_id", "worker:"), ("asset_id", "asset:")),
    "service.work.cancel": (("job_id", "service-job:"),),
    "service.work.reschedule": (("job_id", "service-job:"),),
    "service.job.read": (("job_id", "service-job:"),),
    "capacity.release": (("resource_id", ""),),
}
RESOURCE_INPUTS.update(
    {
        "asset.condition.update": (("asset_id", "asset:"),),
        "fulfillment.read": (("order_id", "fulfillment:"),),
        "supply.work_order.create": (("materials[].inventory_ref", ""),),
        "supply.work_order.read": (("work_order_id", "supply-work:"),),
        "organization.read": (("organization_id", "organization:"),),
        "communication.thread.read": (("thread_id", "thread:"),),
        "communication.message.read": (("message_id", "message:"),),
        "mobility.journey.read": (("journey_id", "journey:"),),
        "mobility.journey.cancel": (("journey_id", "journey:"),),
    }
)
RESOURCE_INPUTS.update(CIVIC_RESOURCE_INPUTS)
RESOURCE_INPUTS.update(INTERRUPTION_RESOURCE_INPUTS)
RESOURCE_INPUTS.update(DEVELOPMENT_RESOURCE_INPUTS)
RESOURCE_INPUTS.update(JOURNEY_RESOURCE_INPUTS)
RESOURCE_INPUTS.update(NOTIFICATION_RESOURCE_INPUTS)
RESOURCE_INPUTS.update(DISPATCH_RESOURCE_INPUTS)


def validate_resource_scope(contract, payload, permissions, *, resolve=None):
    from .access import payload_resource_refs, select_grant

    if payload_resource_refs(contract.capability, payload):
        select_grant(permissions, contract.capability, payload, resolve=resolve)


@lru_cache(maxsize=1)
def _contracts():
    rows = []

    def add(name, kind, owner, description, inputs, outputs, errors=()):
        rows.append(
            CapabilityContract(
                name, kind, owner, description, inputs, outputs, tuple(errors)
            )
        )

    def query(name, owner, description, inputs, outputs):
        add(name, "query", owner, description, inputs, outputs)

    def command(name, owner, description, inputs, outputs, errors=()):
        add(name, "command", owner, description, inputs, outputs, errors)

    calendar_input = {"calendar_ref": ID}
    query(
        "temporal.now.read",
        "temporal",
        "读取指定日历的当地日期、星期和工作日；默认周历未配置节假日。",
        obj({**calendar_input, "at": S}, []),
        record(
            {
                **strings(
                    "now",
                    "local_date",
                    "calendar_ref",
                    "calendar_name",
                    "timezone",
                    "observance",
                ),
                "weekday": {"type": "integer", "minimum": 0, "maximum": 6},
                "is_weekend": B,
                "is_working_day": B,
            }
        ),
    )
    query(
        "temporal.business_days.add",
        "temporal",
        "按声明日历增加工作日，起始日不计入，保留当地时刻；零天保持原时刻。",
        obj(
            {
                **calendar_input,
                "start_at": S,
                "days": {"type": "integer", "minimum": 0, "maximum": 3660},
            },
            ["days"],
        ),
        record({**strings("start_at", "due_at", "calendar_ref"), "days": INTEGER}),
    )
    query(
        "temporal.deadline.status",
        "temporal",
        "查询带时区截止时间的剩余时长；恰好到期时不算逾期。",
        obj({"due_at": ID}, ["due_at"]),
        record({"due_at": S, "remaining_sec": INTEGER, "overdue": B}),
    )
    query(
        "temporal.calendar.read",
        "temporal",
        "读取内容包声明的工作日历、适用范围和节假日安排。",
        obj(calendar_input, []),
        record(
            {
                "calendar": record(
                    {
                        **strings(
                            "calendar_id",
                            "name",
                            "timezone",
                            "valid_from",
                            "valid_until",
                        ),
                        "working_weekdays": arr(INTEGER),
                        "exceptions": META,
                    }
                )
            }
        ),
    )
    storefront_offer = record(
        {
            **strings("offer_id", "name", "sku_ref", "currency"),
            "price": N,
            "available_quantity": INTEGER,
            "available": B,
        }
    )
    contact = record(strings("role_id", "actor_ref", "display_name"))
    storefront = record(
        {
            **strings(
                "storefront_id",
                "organization_ref",
                "app_id",
                "channel",
                "name",
                "place_ref",
            ),
            "is_open": B,
            "offers": arr(storefront_offer),
            "service_resource_refs": arr(S),
            "contacts": arr(contact),
        }
    )
    query(
        "organization.storefront.read",
        "organizations",
        "读取店铺、共享库存可售数量及 Task 绑定的岗位联系人。",
        record({"storefront_id": ID}),
        record({"storefront": nullable(storefront)}),
    )
    query(
        "organization.storefront.search",
        "organizations",
        "按 App 或组织搜索店铺；不同渠道读取同一库存 owner。",
        obj(strings("app_id", "organization_ref", "query")),
        record({"storefronts": arr(storefront)}),
    )
    place = record(
        {
            **strings("place_id", "name", "city", "kind"),
            "latitude": nullable(N),
            "longitude": nullable(N),
            "attributes": META,
        }
    )
    query(
        "spatial.place.read",
        "spatial",
        "查询一个地点；返回位置与公共属性。",
        record({"place_id": ID}),
        record({"place": nullable(place)}),
    )
    query(
        "location.current.read",
        "spatial",
        "查询当前用户位置。",
        obj({}),
        record(
            {
                "actor_ref": S,
                "place_id": nullable(S),
                "place": nullable(place),
                "last_known_place_id": nullable(S),
                "movement": nullable(META),
                "uncertainty": nullable(META),
            }
        ),
    )
    query(
        "spatial.distance.read",
        "spatial",
        "查询两个地点的距离，单位千米。",
        record({"origin": ID, "destination": ID}),
        record({"origin": S, "destination": S, "distance_km": N}),
    )
    weather = record(
        {
            **strings(
                "area_id",
                "area",
                "weather",
                "updated_at",
                "source",
                "severity",
                "impact_scope",
                "admin_level",
            ),
            "temperature_c": nullable(N),
            "aqi": nullable(N),
            "pm25": nullable(N),
            "season": nullable(S),
            "duration_sec": INTEGER,
            "confidence": N,
            "public": B,
            "impact_area_count": INTEGER,
        }
    )
    weather["properties"].update(
        {
            "hazard_kind": S,
            "observed_at": S,
            "rainfall_mm_per_hour": N,
            "wind_speed_mps": N,
        }
    )
    query(
        "weather.observation.read",
        "environment",
        "读取当前已发布气象观测；不提供隐藏的未来天气轨迹。",
        record({"area": ID}),
        weather,
    )
    product = record(
        {
            **strings("product_id", "name", "category", "brand"),
            "attributes": META,
            "active": B,
        }
    )
    sku = record(
        {**strings("sku_id", "product_ref", "name"), "attributes": META, "active": B}
    )
    offer = record(
        {
            **strings(
                "offer_id",
                "provider_ref",
                "name",
                "category",
                "currency",
                "area",
                "valid_from",
                "valid_until",
                "product_ref",
                "sku_ref",
                "channel",
            ),
            "price": N,
            "list_price": N,
            "attributes": META,
            "available": B,
            "active": B,
        }
    )
    query(
        "catalog.product.read",
        "catalog",
        "查询商品档案。",
        record({"product_id": ID}),
        record({"product": nullable(product)}),
    )
    query(
        "catalog.product.search",
        "catalog",
        "按名称和类别搜索商品。",
        obj(strings("query", "category")),
        record({"products": arr(product)}),
    )
    query(
        "catalog.sku.read",
        "catalog",
        "查询规格单元。",
        record({"sku_id": ID}),
        record({"sku": nullable(sku)}),
    )
    query(
        "catalog.offer.read",
        "catalog",
        "查询售卖项目及当前有效价格。",
        record({"offer_id": ID}),
        record({"offer": nullable(offer)}),
    )
    query(
        "catalog.offer.search",
        "catalog",
        "按渠道、商家、地区、品类搜索当前可售项目。",
        obj(
            {
                **strings(
                    "query",
                    "category",
                    "area",
                    "provider_ref",
                    "channel",
                    "product_ref",
                ),
                "keywords": arr(S, maximum=32),
            }
        ),
        record({"offers": arr(offer)}),
    )
    inventory = record(
        {
            **strings("item_id", "sku_ref", "facility_ref", "area", "category", "unit"),
            "available": B,
            "available_quantity": INTEGER,
            "stock_quantity": INTEGER,
            "temporarily_unavailable": B,
            "total_quantity": INTEGER,
        },
        [
            "item_id",
            "available",
            "available_quantity",
            "stock_quantity",
            "temporarily_unavailable",
        ],
    )
    query(
        "inventory.item.read",
        "inventory",
        "读取共享库存与临时不可售状态。",
        record({"item_id": ID}),
        inventory,
    )
    capacity = record(
        {
            **strings("resource_id", "owner_ref", "kind"),
            "capacity": INTEGER,
            "service_minutes": INTEGER,
            "allocated": obj({}, extra=INTEGER),
            "queue": META,
            "available": INTEGER,
            "estimated_wait_minutes": INTEGER,
        }
    )
    query(
        "capacity.read",
        "capacity",
        "读取可用服务容量与估计等待时间。",
        record({"resource_id": ID}),
        record({"resource": nullable(capacity)}),
    )
    command(
        "capacity.reserve",
        "capacity",
        "原子占用容量；相同预约标识重复占用不会增加数量。",
        obj(
            {
                "resource_id": ID,
                "reservation_id": ID,
                "quantity": {"type": "integer", "minimum": 1},
            },
            ["resource_id", "reservation_id"],
        ),
        record({"resource_id": S, "reservation_id": S, "wait_minutes": INTEGER}),
        [
            "capacity_unavailable",
            "invalid_reservation",
            "capacity_queue_pending",
            "capacity_request_conflict",
        ],
    )
    command(
        "capacity.request",
        "capacity",
        "按到达顺序排队，实际授予容量后才允许开始工作。",
        record(
            {
                "resource_id": ID,
                "reservation_id": ID,
                "quantity": {"type": "integer", "minimum": 1},
            }
        ),
        record(
            {
                "resource_id": S,
                "reservation_id": S,
                "status": {"type": "string", "enum": ["queued", "allocated"]},
            }
        ),
        ["invalid_capacity_request", "capacity_request_conflict"],
    )
    command(
        "capacity.release",
        "capacity",
        "释放指定预约持有的容量。",
        record({"resource_id": ID, "reservation_id": ID}),
        record({"released": S}),
        ["invalid_release", "capacity_forbidden"],
    )
    command(
        "inventory.restock",
        "inventory",
        "补充已有库存单元；不创建不存在的商品。",
        obj(
            {
                "entity_id": ID,
                "quantity": {"type": "integer", "minimum": 1},
                "process_id": S,
            },
            ["entity_id", "quantity"],
        ),
        record({"entity_id": S, "quantity": INTEGER}),
    )
    command(
        "communication.message.send",
        "communication",
        "向明确收件人发送消息，经过声明延迟后投递。",
        obj(
            {
                **strings(
                    "message_id", "thread_id", "organization_ref", "channel", "subject"
                ),
                "recipient_ref": ID,
                "body": ID,
                "delivery_delay_sec": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 86400,
                },
            },
            ["recipient_ref", "body"],
        ),
        record({"status": S, "message_id": S, "thread_id": S}),
        ["invalid_message", "invalid_thread_id", "duplicate_message"],
    )
    query(
        "information.public.search",
        "information",
        "检索已发布的公共通报；不返回内部观察、未发布计划或政策生效推断。",
        obj(
            {
                "topic": S,
                "area": S,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            }
        ),
        record(
            {
                "observations": arr(
                    record(
                        {
                            **strings(
                                "observation_id",
                                "source_ref",
                                "source_name",
                                "topic",
                                "area",
                                "published_at",
                            ),
                            "payload": META,
                        }
                    )
                )
            }
        ),
    )
    from .app_contracts import extend_app_contracts

    extend_app_contracts(add)
    from .civic_contracts import extend_assurance_contracts, extend_civic_contracts
    from .development_contracts import extend_development_contracts
    from .interruption_contracts import extend_interruption_contracts

    extend_development_contracts(add)
    from .journey_contracts import extend_journey_contracts

    extend_journey_contracts(add)
    from .notification_contracts import extend_notification_contracts

    extend_notification_contracts(add)
    extend_interruption_contracts(add)
    extend_civic_contracts(add)
    extend_assurance_contracts(add)
    return {row.capability: row for row in rows}


def capabilities():
    return deepcopy(_contracts())


def capability(name, *, kind=None):
    result = _contracts().get(name)
    if result is None or (kind is not None and result.kind != kind):
        raise AuthoringError(
            "unpublished_capability",
            str(name),
            "no published contract for this operation kind",
        )
    return deepcopy(result)


def validate_registry(registry):
    owners = {
        "query": registry.query_producers(),
        "command": registry.command_producers(),
    }
    for contract in _contracts().values():
        if owners[contract.kind].get(contract.capability) != contract.owner:
            raise AuthoringError(
                "capability_owner_mismatch",
                contract.capability,
                "published capability has no matching domain owner",
            )


def public_resource_ref(name, payload, actor_id):
    """Explicit routing for public operations; owners still validate identity."""
    if name in {"asset.list", "service.job.list"}:
        return "owner:" + actor_id
    if name == "workforce.search":
        return "workforce:" + payload.get("organization_ref", "public")
    if name in {"mobility.conditions.read", "simulation.regional_driver.read"}:
        return payload["area"]
    if name == "simulation.signal.read":
        return "macro:" + payload["factor"]
    if name == "communication.inbox.read":
        return "communication-mailbox:" + actor_id
    references = RESOURCE_INPUTS.get(name, ())
    if len(references) == 1 and references[0][0] in payload:
        field, prefix = references[0]
        value = str(payload[field])
        return value if prefix and value.startswith(prefix) else prefix + value
    return ""


def operation_inventory(registry):
    """Separate registered internal operations from schema-backed public ones."""
    published = capabilities()
    rows = []
    for kind, owners in (
        ("query", registry.query_producers()),
        ("command", registry.command_producers()),
    ):
        for name, owner in sorted(owners.items()):
            contract = published.get(name)
            rows.append(
                {
                    "name": name,
                    "kind": kind,
                    "owner": owner,
                    "published": contract is not None,
                    "contract": contract.as_dict() if contract is not None else None,
                }
            )
    return rows
