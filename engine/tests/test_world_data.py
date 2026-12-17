import hashlib
import json
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.world_data import (
    load_world_data_pack,
    resolve_world_data_plan,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )


def test_offline_pack_verifies_shards_and_resolves_selectors(tmp_path, monkeypatch):
    pack_root = tmp_path / "packs" / "city-commerce" / "2026-08"
    shard_path = pack_root / "commerce-hailan.json"
    _write_json(
        shard_path,
        {
            "engine_version": "lifeworld-v2.7",
            "schema_id": "lifeworld.world-data-shard",
            "operations": [
                {
                    "operation": "add",
                    "collection": "products",
                    "data": {
                        "product_id": "PACK-P01",
                        "name": "离线数据包商品",
                        "category": "日用品",
                    },
                }
            ],
        },
    )
    shard_digest = hashlib.sha256(shard_path.read_bytes()).hexdigest()
    _write_json(
        pack_root / "manifest.json",
        {
            "schema_id": "lifeworld.world-data-pack",
            "engine_version": "lifeworld-v2.7",
            "pack_id": "city-commerce",
            "version": "2026-08",
            "generated_at": "2026-08-25T00:00:00+08:00",
            "regions": ["hailan"],
            "domains": ["commerce"],
            "license": {"id": "test-data-license"},
            "default_provenance": {
                "source_id": "test:offline-crawl",
                "data_mode": "observed",
                "observed_at": "2026-08-20T00:00:00+08:00",
                "confidence": 0.9,
            },
            "shards": [
                {
                    "path": shard_path.name,
                    "sha256": shard_digest,
                    "regions": ["hailan"],
                    "domains": ["commerce"],
                }
            ],
        },
    )
    monkeypatch.setenv("LIFEWORLD_WORLD_DATA_ROOT", str(tmp_path / "packs"))

    loaded = load_world_data_pack(pack_root)
    operations, dynamics = loaded.load_operations(
        {"regions": ["hailan"], "domains": ["commerce"]}
    )
    assert operations[0]["data"]["product_id"] == "PACK-P01"
    assert operations[0]["provenance"]["data_mode"] == "observed"
    assert dynamics == {}

    plan = resolve_world_data_plan(
        {
            "base_packs": [
                {
                    "ref": "world-data://city-commerce@2026-08",
                    "selectors": {
                        "regions": ["hailan"],
                        "domains": ["commerce"],
                    },
                }
            ]
        },
        persona_overlay=None,
        task_overlay=None,
    )
    assert plan["base_packs"][0]["content_digest"] == loaded.content_digest

    shard_path.write_text("{}", encoding="utf-8")
    with pytest.raises(AppPackageError, match="digest mismatch"):
        load_world_data_pack(pack_root)


def test_world_data_rejects_a_geography_attachment(tmp_path):
    pack_root = tmp_path / "city-commerce" / "2026-08"
    pack_root.mkdir(parents=True)
    shard_path = pack_root / "commerce.json"
    _write_json(
        shard_path,
        {
            "engine_version": "lifeworld-v2.7",
            "schema_id": "lifeworld.world-data-shard",
            "operations": [],
        },
    )
    _write_json(
        pack_root / "manifest.json",
        {
            "schema_id": "lifeworld.world-data-pack",
            "engine_version": "lifeworld-v2.7",
            "pack_id": "city-commerce",
            "version": "2026-08",
            "generated_at": "2026-08-25T00:00:00+08:00",
            "regions": ["hailan"],
            "domains": ["commerce"],
            "license": {"id": "test-data-license"},
            "default_provenance": {"data_mode": "synthetic"},
            "shards": [
                {
                    "path": shard_path.name,
                    "sha256": hashlib.sha256(shard_path.read_bytes()).hexdigest(),
                    "regions": ["hailan"],
                    "domains": ["commerce"],
                }
            ],
            "geography": {
                "path": "geography.json",
                "sha256": "0" * 64,
            },
        },
    )

    with pytest.raises(AppPackageError, match="geography"):
        load_world_data_pack(pack_root)
