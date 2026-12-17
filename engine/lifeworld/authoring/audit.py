"""Content density describes functioning relations, separately from base-world size."""

from collections import Counter
from pathlib import Path

from .fixture import build_fixture, read_json, owned


def audit_fixture(path):
    path = Path(path).resolve()
    fixture = read_json(path)
    world, _ = build_fixture(path)
    authored = Counter()
    for relative in fixture["overlays"]:
        for operation in read_json(owned(path.parent, relative))["operations"]:
            authored[operation["collection"]] += 1
    organizations = world.get_system("organizations")
    relations = []
    for identity, row in organizations.supply_links.items():
        shops = [
            shop["storefront_id"]
            for shop in organizations.storefronts.values()
            if shop["organization_ref"] == row["organization_ref"]
            and any(
                world.get_system("catalog").offers[offer]["sku_ref"] == row["sku_ref"]
                for offer in shop["offer_refs"]
            )
        ]
        relations.append(
            {
                "supply_link": identity,
                "organization": row["organization_ref"],
                "facility": row["facility_ref"],
                "inventory": row["inventory_ref"],
                "sku": row["sku_ref"],
                "storefronts": sorted(shops),
            }
        )
    apps = []
    for app in world.apps.values():
        package = app._package_manifest
        programs = [action for action in package.actions if action.kind == "kernel"]
        apps.append(
            {
                "app_id": app.app_id,
                "queries": [
                    op.name
                    for op in package.interaction.operations
                    if op.interaction_kind == "query"
                ],
                "commands": [
                    op.name
                    for op in package.interaction.operations
                    if op.interaction_kind != "query"
                ],
                "capabilities": sorted(
                    {
                        step["capability"]
                        for action in programs
                        for step in action.program["reads"] + action.program["writes"]
                    }
                ),
                "journey": dict(package.product_contract.journey),
                "phase_exemptions": dict(package.product_contract.phase_exemptions),
                "public_assets": list(package.client.assets),
            }
        )
    return {
        "schema_id": "lifeworld.content-density-card",
        "fixture": str(path),
        "authored_overlay_records": dict(sorted(authored.items())),
        "assembled_world": {
            "organizations": len(organizations.organizations),
            "storefronts": len(organizations.storefronts),
            "stock_records": len(world.get_system("inventory").items),
            "bound_actor_contacts": len(organizations.role_contacts),
        },
        "supply_relations": relations,
        "apps": apps,
        "processes": world.get_system("organization_processes").report(),
        "manual_acceptance_required": [
            "调研来源及现实业务差异",
            "界面可理解性与正常用户旅程",
            "LLM Actor 多轮策略与知识边界",
            "Task 评分的正例和反例",
            "关闭相关过程后业务后果消失的消融证据",
        ],
        "interpretation": "此卡统计声明和真实装配关系。基础世界的实体数量不计作本包新增内容；数量和流程存在不等于拟真度已验收。",
    }
