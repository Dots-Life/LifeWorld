"""Explicit public contracts for the maintained application dependency surface.

These declarations follow the canonical domain handlers. They are not schemas
inferred from package requests, arbitrary return dictionaries, or Python types.
Nested owner-defined business records remain explicitly extensible objects;
operation inputs and top-level result fields are closed.
"""

from ..core.async_contracts import (
    PUBLIC_ACTION_SCHEMA,
    PUBLIC_REQUEST_SCHEMAS,
    PUBLIC_RESULT_SCHEMA,
    READ_SCHEMA,
)
from ..core.service_work_contracts import WORK_VIEW
from .schema import array_schema as arr
from .schema import nullable
from .schema import object_schema as obj

S = {"type": "string"}
ID = {"type": "string", "minLength": 1}
N = {"type": "number"}
INTEGER = {"type": "integer"}
B = {"type": "boolean"}
META = obj({}, extra=True)
EMPTY = obj({})


def fields(*names):
    return {name: S for name in names}


def record(properties, required=None):
    return obj(properties, list(properties) if required is None else required)


def extend_app_contracts(add):
    from ..core.dispatch_contracts import CONTRACTS as DISPATCH_CONTRACTS

    for name, (kind, inputs, outputs) in DISPATCH_CONTRACTS.items():
        add(
            name,
            kind,
            "fulfillment",
            "发货机构安排实际出库与配送；取件后须另行办理退货。",
            inputs,
            outputs,
        )

    def q(name, owner, inputs, outputs, description="读取当前身份可见的领域记录。"):
        add(name, "query", owner, description, inputs, outputs)

    def c(
        name,
        owner,
        inputs,
        outputs,
        errors=(),
        description="由所属领域校验并提交业务变更。",
    ):
        add(name, "command", owner, description, inputs, outputs, errors)

    q(
        "resource.account.read",
        "resources",
        record({"resource_id": ID}),
        record(
            {
                "account": nullable(
                    record(
                        {
                            "account_ref": S,
                            "resource_id": S,
                            "holder_ref": S,
                            "balance": INTEGER,
                            "held": INTEGER,
                            "available": INTEGER,
                        }
                    )
                )
            }
        ),
    )
    c(
        "resource.retire",
        "resources",
        record(
            {
                "resource_id": ID,
                "amount": {"type": "integer", "minimum": 1},
                "reason": ID,
            }
        ),
        record({"account_ref": S, "amount": INTEGER}),
    )
    for name, schema in PUBLIC_REQUEST_SCHEMAS.items():
        c(
            name,
            "async",
            schema,
            PUBLIC_RESULT_SCHEMA,
            (
                "async_principal_required",
                "invalid_async_request",
                "invalid_async_action",
                "async_reference_exists",
                "async_not_found",
                "async_owner_mismatch",
                "async_not_pending",
                "async_revision_conflict",
                "async_not_blocked",
                "invalid_async_response",
                "async_response_not_accepted",
            ),
            "包在共享事务中申请、补件或取消待办；结果不授予跨领域写入权。",
        )
    q(
        "async.request.read",
        "async",
        READ_SCHEMA,
        record({"action": nullable(PUBLIC_ACTION_SCHEMA)}),
        "读取本人待办及已经发布的结果；不返回未来结果、接受材料清单或调度参数。",
    )
    for name, owner, inputs, key, value in [
        ("asset.list", "assets", obj(fields("kind")), "assets", arr(META)),
        (
            "fulfillment.read",
            "fulfillment",
            record({"order_id": ID}),
            "fulfillment",
            nullable(META),
        ),
        ("fulfillment.list", "fulfillment", EMPTY, "fulfillments", arr(META)),
        (
            "information.search",
            "information",
            obj(fields("topic", "area")),
            "observations",
            arr(META),
        ),
        (
            "organization.read",
            "organizations",
            record({"organization_id": ID}),
            "organization",
            nullable(META),
        ),
        (
            "organization.search",
            "organizations",
            obj(fields("kind", "place_id")),
            "results",
            arr(META),
        ),
        (
            "policy.read",
            "policy",
            obj(fields("policy_id", "kind", "jurisdiction")),
            "policy",
            nullable(META),
        ),
        (
            "policy.search",
            "policy",
            obj(fields("kind", "jurisdiction")),
            "policies",
            arr(META),
        ),
        (
            "policy.records.read",
            "policy",
            EMPTY,
            "records",
            record(
                {
                    "applications": arr(META),
                    "insurance_claims": arr(META),
                    "tax_filings": arr(META),
                }
            ),
        ),
        (
            "reputation.post.read",
            "reputation",
            record({"post_id": ID}),
            "post",
            nullable(META),
        ),
        (
            "reputation.posts.search",
            "reputation",
            obj(
                {"topic": S, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}
            ),
            "posts",
            arr(META),
        ),
        (
            "reputation.reviews.search",
            "reputation",
            obj(fields("entity_ref")),
            "reviews",
            arr(META),
        ),
        (
            "risk.incidents.read",
            "risk",
            obj(fields("domain", "area")),
            "incidents",
            arr(META),
        ),
        (
            "service.job.read",
            "service_execution",
            record({"job_id": ID}),
            "job",
            nullable(WORK_VIEW),
        ),
        ("service.job.list", "service_execution", EMPTY, "jobs", arr(WORK_VIEW)),
        (
            "supply.work_order.read",
            "supply_chain",
            record({"work_order_id": ID}),
            "work_order",
            nullable(META),
        ),
        ("supply.work_order.list", "supply_chain", EMPTY, "work_orders", arr(META)),
        (
            "workforce.search",
            "workforce",
            obj(
                fields(
                    "skill",
                    "organization_ref",
                    "organization_kind",
                    "occupation",
                    "worker_kind",
                    "area",
                )
            ),
            "workers",
            arr(META),
        ),
        ("workforce.assignments.read", "workforce", EMPTY, "assignments", arr(META)),
        (
            "mobility.journey.read",
            "mobility",
            record({"journey_id": ID}),
            "journey",
            nullable(META),
        ),
    ]:
        q(name, owner, inputs, record({key: value}))
    q(
        "communication.inbox.read",
        "communication",
        obj({"unread_only": B, "include_sent": B}),
        record({"messages": arr(META)}),
    )
    q(
        "communication.thread.read",
        "communication",
        record({"thread_id": ID}),
        record({"thread_id": S, "messages": arr(META)}),
    )
    c(
        "communication.message.read",
        "communication",
        record({"message_id": ID}),
        record(fields("message_id", "status")),
        ("message_unavailable",),
    )
    q(
        "market.price.read",
        "market",
        record(fields("area", "category")),
        record({**fields("area", "category"), "price": N}),
    )
    q(
        "spatial.poi.search",
        "spatial",
        obj(fields("area", "area_id", "category")),
        record({**fields("area", "category"), "results": arr(META)}),
    )
    q(
        "transit.departures.read",
        "transit",
        obj(
            {
                **fields("place_id", "area"),
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            }
        ),
        record({"place": S, "departures": arr(META), "observed_at": S}),
    )
    q(
        "reputation.entity.read",
        "reputation",
        record({"entity_ref": ID}),
        record(
            {
                "entity_ref": S,
                "rating": nullable(N),
                "review_count": INTEGER,
                "complaint_count": INTEGER,
            },
            ["entity_ref", "rating", "review_count"],
        ),
    )
    q(
        "simulation.signal.read",
        "simulation",
        record({"factor": ID}),
        record(
            {
                "factor": ID,
                "published": B,
                "value": N,
                "unit": S,
                "updated_at_sec": INTEGER,
            },
            ["factor", "published"],
        ),
        "读取单个背景指数；软件包显式授权并自主决定业务影响；未发布不返回默认值。",
    )
    q(
        "simulation.regional_driver.read",
        "simulation",
        record({"area": ID, "component": ID}),
        record(
            {
                **fields("area", "component"),
                "published": B,
                "value": N,
                "updated_at_sec": INTEGER,
            },
            ["area", "component", "published"],
        ),
        "读取具名区域信号；未发布时 published=false，不假定默认真值。",
    )
    c(
        "asset.condition.update",
        "assets",
        obj({"asset_id": ID, "condition": ID, "detail": S}, ["asset_id", "condition"]),
        record(fields("asset_id", "condition")),
        ("asset_not_found", "invalid_condition"),
    )
    review = {
        "entity_ref": ID,
        "content": ID,
        "rating": {"type": "number", "minimum": 1, "maximum": 5},
        **fields("review_id", "kind", "topic"),
        "verified": B,
        "attributes": META,
        "tags": arr(S),
        "images": arr(S),
    }
    c(
        "reputation.review.submit",
        "reputation",
        obj(review, ["entity_ref", "content", "rating"]),
        record(fields("review_id", "status")),
        ("invalid_review", "review_id_conflict"),
    )
    material = obj(
        {"inventory_ref": ID, "quantity": {"type": "integer", "minimum": 1}, "name": S},
        ["inventory_ref"],
    )
    c(
        "supply.work_order.create",
        "supply_chain",
        obj(
            {
                **fields(
                    "work_order_id",
                    "organization_ref",
                    "product_name",
                    "destination_place_id",
                ),
                "materials": {**arr(material), "minItems": 1},
                "stage_seconds": obj(
                    {
                        name: INTEGER
                        for name in [
                            "procurement",
                            "production",
                            "quality_check",
                            "shipment",
                        ]
                    }
                ),
                "quality_pass_rate": {"type": "number", "minimum": 0, "maximum": 1},
            },
            ["materials"],
        ),
        record(fields("work_order_id", "status")),
        ("invalid_work_order", "material_unavailable"),
    )
    work = {
        **{
            name: ID
            for name in ("worker_id", "asset_id", "customer_ref", "service_type")
        },
        "job_id": S,
        "asset_right": {"type": "string", "enum": ["access", "alter"]},
        "start_sec": {"type": "integer", "minimum": 0},
        "end_sec": {"type": "integer", "minimum": 1},
    }
    q(
        "service.work.check",
        "service_execution",
        record({**work, "exclude_job_id": S}),
        record({"available": B, "code": S, "reason": S}),
    )
    c(
        "service.work.schedule",
        "service_execution",
        record({**work, "job_id": ID, "business_ref": ID, "service_group": S}),
        record({"job_id": ID, "status": S}),
        (
            "service_dispatch_forbidden",
            "service_consent_required",
            "service_asset_unavailable",
            "service_area_unavailable",
            "worker_unavailable",
            "service_work_exists",
        ),
        description="受委托机构安排真实人员作业，检查人员、场所授权和时间占用；订单和收款由机构维护。",
    )
    c(
        "service.work.cancel",
        "service_execution",
        record({"job_id": ID}),
        record({"job_id": ID, "status": S}),
        ("service_work_not_found", "service_visit_started"),
    )
    c(
        "service.work.reschedule",
        "service_execution",
        record(
            {
                "job_id": ID,
                "start_sec": INTEGER,
                "end_sec": INTEGER,
                "expected_start_sec": INTEGER,
            }
        ),
        record({"job_id": ID, "status": S}),
        (
            "service_work_not_found",
            "service_visit_started",
            "service_schedule_changed",
            "worker_unavailable",
        ),
    )
    route_fields = {
        **fields(
            "origin",
            "destination",
            "mode",
            "traffic_level",
            "destination_weather",
            "forecast_generated_at",
            "line_name",
            "transit_mode",
            "board_stop",
            "alight_stop",
            "departure_at",
            "arrival_at",
        ),
        "distance_km": nullable(N),
        **{
            key: N
            for key in [
                "duration_min",
                "destination_congestion",
                "walk_min",
                "wait_min",
                "ride_min",
            ]
        },
        "eta_range_min": arr(N),
        "geometry": arr(arr(N)),
        "steps": arr(META),
        "fare": META,
        "alternatives": INTEGER,
    }
    q(
        "mobility.route.estimate",
        "mobility",
        obj({**fields("origin", "destination", "dest", "mode")}, ["origin"]),
        record(
            route_fields,
            [
                "origin",
                "destination",
                "mode",
                "distance_km",
                "duration_min",
                "geometry",
                "steps",
                "forecast_generated_at",
            ],
        ),
    )
    q(
        "mobility.conditions.read",
        "mobility",
        record({"area": ID}),
        record(
            {
                **fields("area", "level", "observed_at", "weather"),
                "congestion": N,
                "active_disruptions": INTEGER,
                "roads": arr(META),
                "revision": INTEGER,
            },
            ["area", "level", "weather", "congestion", "active_disruptions", "roads"],
        ),
    )
    q(
        "mobility.map.overview",
        "mobility",
        EMPTY,
        record(
            {
                "city": META,
                "bounds": META,
                "districts": arr(S),
                "waterways": arr(META),
                "roads": arr(META),
                "places": arr(META),
                "transit_stops": arr(META),
                "traffic": META,
                "buildings": arr(META),
            }
        ),
    )
    c(
        "mobility.journey.start",
        "mobility",
        obj(
            {
                **fields(
                    "entity_ref", "origin", "destination", "dest", "mode", "journey_id"
                )
            }
        ),
        record({"journey_id": S, "status": S, "route": META}),
        (
            "invalid_journey",
            "journey_forbidden",
            "navigation_mode_unsupported",
            "route_unavailable",
            "journey_exists",
        ),
    )
    c(
        "mobility.journey.cancel",
        "mobility",
        obj({"journey_id": ID, "reason": S}, ["journey_id"]),
        record(fields("journey_id", "status")),
        ("journey_unavailable", "journey_forbidden"),
    )
