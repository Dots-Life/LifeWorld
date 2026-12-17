"""Organization + App bundle: shared resources, role ceilings and real processes."""

import json
from pathlib import Path

from .scaffold import ref, scaffold_app

ORGANIZATION_ARCHETYPES = ("retail", "information")


def scaffold_organization(destination, *, package_id, name, archetype):
    if archetype not in ORGANIZATION_ARCHETYPES:
        raise ValueError("unknown organization archetype")
    root = Path(destination).resolve()
    if root.exists():
        raise FileExistsError(root)
    app = scaffold_app(
        root / "app",
        app_id=package_id,
        name=name,
        archetype={
            "retail": "catalog",
            "information": "information",
        }[archetype],
    )
    org = "organization:author:" + package_id

    def read(path):
        return json.loads(path.read_text())

    def write(path, value):
        path.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    organization = root / "organization"
    organization.mkdir()
    overlay = read(app / "world-overlay.json")
    if archetype == "retail":
        warehouse = org + ":warehouse"
        overlay["operations"].append(
            {
                "operation": "add",
                "collection": "organizations",
                "data": {
                    "organization_id": warehouse,
                    "parent_ref": org,
                    "name": name + "配送仓",
                    "kind": "warehouse",
                    "place_id": "place:author:" + package_id,
                    "opening_hours": {"default": [[0, 24]]},
                },
            }
        )
        for row in overlay["operations"]:
            if row["collection"] in {"inventory", "supply_links"}:
                row["data"]["facility_ref"] = warehouse
    manifest = {
        "schema_id": "lifeworld.organization-package",
        "engine_version": "lifeworld-v2.7",
        "package_id": package_id,
        "version": "1.0.0",
        "description": name + "：运营作者组合样板，需业务调研和拟真度验收。",
        "world_overlay": "world-overlay.json",
        "actor_roles": [
            {
                "role_id": "service-desk",
                "actor_kinds": ["service_worker"],
                "authority_ceiling": {
                    "capabilities": [
                        {
                            "capability": "communication.message.send",
                            "resource_scope": ["thread:*"],
                        }
                    ],
                    "fulfillment_modes": ["keeps_promises"],
                    "outcome_ids": ["send_message", "no_message"],
                },
                "default_attributes": {
                    "organization_ref": org,
                    "private_data_collections": [],
                },
                "default_projection": {
                    "subject_refs": [],
                    "area_refs": ["place:author:" + package_id],
                    "jurisdiction_refs": [],
                    "organization_refs": [org],
                    "institution_refs": [],
                    "route_refs": [],
                    "resource_patterns": [],
                    "allow_public": True,
                    "allowed_fields": [],
                    "denied_fields": ["credentials", "verifier", "internal_state"],
                },
            }
        ],
        "app_dependencies": ["app://" + package_id + "@1.0.0"],
    }
    fixture = read(app / "fixture.json")
    fixture["overlays"] = ["organization/world-overlay.json"]
    fixture["apps"][0]["path"] = "app"
    if archetype == "service":
        process = {
            "schema_id": "lifeworld.organization-process",
            "engine_version": "lifeworld-v2.7",
            "organization_ref": org,
            "permissions": [
                {
                    "capability": "communication.message.send",
                    "resource_patterns": ["thread:*"],
                }
            ],
            "processes": [
                {
                    "process_id": "booking-followup",
                    "event_subscriptions": {
                        "ReservationCreated": {"scope": "organization"},
                        "ReservationCancelled": {"scope": "organization"},
                    },
                    "instance_key": ref("event.payload.reservation_id"),
                    "event_scope": {"organization_ref": org},
                    "initial_state": "unseen",
                    "states": ["unseen", "booked", "acknowledged", "cancelled"],
                    "rules": [
                        {
                            "rule_id": "created",
                            "from_state": "unseen",
                            "to_state": "booked",
                            "trigger": {
                                "kind": "event",
                                "event_type": "ReservationCreated",
                                "payload_equals": {},
                            },
                            "effects": [],
                            "timers": [
                                {"timer_id": "acknowledge", "after_seconds": 60}
                            ],
                        },
                        {
                            "rule_id": "cancel-before-ack",
                            "from_state": "booked",
                            "to_state": "cancelled",
                            "trigger": {
                                "kind": "event",
                                "event_type": "ReservationCancelled",
                                "payload_equals": {},
                            },
                            "effects": [],
                            "timers": [],
                        },
                        {
                            "rule_id": "cancel-after-ack",
                            "from_state": "acknowledged",
                            "to_state": "cancelled",
                            "trigger": {
                                "kind": "event",
                                "event_type": "ReservationCancelled",
                                "payload_equals": {},
                            },
                            "effects": [],
                            "timers": [],
                        },
                        {
                            "rule_id": "acknowledge",
                            "from_state": "booked",
                            "to_state": "acknowledged",
                            "trigger": {"kind": "timer", "timer_id": "acknowledge"},
                            "effects": [
                                {
                                    "capability": "communication.message.send",
                                    "resource_ref": {
                                        "$concat": ["thread:", ref("instance_id")]
                                    },
                                    "payload": {
                                        "thread_id": {
                                            "$concat": ["thread:", ref("instance_id")]
                                        },
                                        "recipient_ref": ref("origin.payload.user"),
                                        "body": "您的预约已登记。请以预约页面的日期、时间和当前状态为准；如需取消，可在原页面办理。",
                                    },
                                }
                            ],
                            "timers": [],
                        },
                    ],
                }
            ],
        }
        manifest["processes"] = "processes.json"
        fixture["processes"] = ["organization/processes.json"]
        write(organization / "processes.json", process)
    write(organization / "package.json", manifest)
    write(organization / "world-overlay.json", overlay)
    write(root / "fixture.json", fixture)
    scenarios = read(app / "scenarios.json")
    scenarios["fixture"] = "fixture.json"
    if archetype == "service":
        scenarios["cases"][0]["steps"].append({"kind": "sleep", "seconds": 120})
    if archetype == "service":
        scenarios["cases"][0]["steps"].extend(
            [
                {
                    "kind": "call",
                    "id": "cancel_after_ack",
                    "operation": package_id + ".cancel",
                    "arguments": {
                        "reservation_id": ref("results.rebook.reservation_id")
                    },
                    "request_id": "cancel-after-ack",
                },
                {"kind": "process_report", "id": "audit"},
                {
                    "kind": "assert",
                    "actual": ref("results.audit.rule_coverage"),
                    "operator": "equals",
                    "expected": {
                        org + "|booking-followup": {
                            "created": 2,
                            "cancel-before-ack": 1,
                            "cancel-after-ack": 1,
                            "acknowledge": 1,
                        }
                    },
                    "because": "两笔预约分别覆盖通知前取消和通知后取消，旧 timer 不能发送第一笔预约的通知。",
                },
            ]
        )
    write(root / "scenarios.json", scenarios)
    (root / "README.md").write_text(
        f"""# {name}：组织与 App 组合

organization/ 是可安装的组织包，app/ 是独立 App 包。组织持有实体、资源、营业安排、供货关系和岗位上限；Task 选择岗位 Actor 的人物、策略、实际权限和业务动作。

运行 `python scripts/content_author.py check {root.name}/fixture.json`、`verify {root.name}/scenarios.json` 和 `preview {root.name}/fixture.json`。请从实际所在目录调整路径。

用 `install app --registry <registry>` 与 `install organization --registry <registry>` 安装两个版本，Task 分别引用 `app://{package_id}@1.0.0`、`organization://{package_id}@1.0.0`。正式编译使用现有 LIFEWORLD_CONTENT_PACKAGE_ROOT；同一个目录还须包含 Task 引用的 world/persona/actor 包。已发布版本不可覆盖。

客服角色为 `organization://{package_id}@1.0.0#service-desk`。Task 配置该角色实例后，才可在 storefront.contact_role_ids 中公开对应联系入口。样板的岗位上限只允许通信；提供退款、预约等动作前须有调研依据，并同步声明岗位上限、Task grant、outcome.domain_intents 和 business_actions 的字段范围。

开发 fixture 不配置 LLM Actor，不构成正式评测或客服真实性验收。零售样板支持共享库存与店铺浏览；采购履约、结算、退差价等新增语义需要已有领域能力的完整实现与验收，不能把文案写成已生效业务。服务样板支持容量受限的预约、取消和按订单关联的异步通知。信息样板读取当前真实世界观测，不伪造预报。
""",
        encoding="utf-8",
    )
    return root
