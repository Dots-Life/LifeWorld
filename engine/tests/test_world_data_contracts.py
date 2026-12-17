from pathlib import Path

import pytest

from lifeworld.apps.package_schema import (
    AppPackageError,
    permission_profile_from_dict,
    validate_permission_subset,
)
from lifeworld.world_data import (
    normalize_overlay,
    resolve_world_data_plan,
    validate_resolved_world_data_plan,
)

ROOT = Path(__file__).resolve().parents[1]


def test_world_data_plan_requires_explicit_base_pack_and_round_trips():
    with pytest.raises(AppPackageError, match="explicit object"):
        resolve_world_data_plan(
            None,
            persona_overlay=None,
            task_overlay=None,
        )

    plan = resolve_world_data_plan(
        {
            "base_packs": [
                {
                    "ref": "world-data://xihe-minitown@1.3.0",
                    "selectors": {"regions": ["hailan-xihe"]},
                }
            ]
        },
        persona_overlay=None,
        task_overlay=None,
    )
    assert plan["engine_version"] == "lifeworld-v2.7"
    assert plan["schema_id"] == "lifeworld.world-data-plan"
    assert validate_resolved_world_data_plan(plan) == plan

    with pytest.raises(AppPackageError, match="world-data://"):
        resolve_world_data_plan(
            {"base_packs": [{"ref": "builtin://synthetic-core@1"}]},
            persona_overlay=None,
            task_overlay=None,
        )


def test_high_volume_collection_fields_fail_closed():
    with pytest.raises(
        AppPackageError, match="unknown world data catalog_offers fields"
    ):
        normalize_overlay(
            {
                "engine_version": "lifeworld-v2.7",
                "schema_id": "lifeworld.world-overlay",
                "overlay_id": "organization:typo",
                "scope": "organization",
                "default_provenance": {
                    "source_id": "organization:typo",
                    "data_mode": "synthetic",
                },
                "operations": [
                    {
                        "operation": "add",
                        "collection": "catalog_offers",
                        "data": {
                            "offer_id": "offer:typo",
                            "provider_ref": "organization:test",
                            "name": "测试商品",
                            "category": "test",
                            "chanell": "shop",
                        },
                    }
                ],
            },
            expected_scope="organization",
        )


def test_permission_subset_checks_every_granted_resource():
    requested = permission_profile_from_dict(
        "shop",
        {
            "kernel": [
                {
                    "capability": "catalog.offer.search",
                    "resources": ["catalog-channel:shop"],
                    "constraints": {"channel": "shop"},
                }
            ]
        },
    )
    granted = permission_profile_from_dict(
        "shop",
        {
            "kernel": [
                {
                    "capability": "catalog.offer.search",
                    "resources": [
                        "catalog-channel:shop",
                        "catalog-channel:grocery",
                    ],
                    "constraints": {"channel": "shop"},
                }
            ]
        },
    )

    with pytest.raises(AppPackageError, match="unrequested capability"):
        validate_permission_subset(granted, requested)
