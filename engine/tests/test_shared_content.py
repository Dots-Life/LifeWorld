import hashlib
import json
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.composition.values import resolve
from lifeworld.content.shared import collect_shared, content_catalog, validate_catalog

ROOT = Path(__file__).resolve().parents[1]


def catalog_value():
    return {
        "schema_id": "lifeworld.shared-content",
        "engine_version": "lifeworld-v2.7",
        "namespace": "life",
        "terms": {
            "currency.cny": {
                "label": "人民币",
                "category": "currency",
                "description": "测试共用语汇",
            }
        },
        "references": {
            "currency": {
                "label": "人民币",
                "kind": "currency",
                "value": "CNY",
            }
        },
    }


def make_pack(tmp_path, monkeypatch):
    root = tmp_path / "world-data"
    pack = root / "common-life" / "0.1.0"
    shard = pack / "catalog-source.json"
    shard.parent.mkdir(parents=True)
    shard.write_text(
        json.dumps(
            {
                "engine_version": "lifeworld-v2.7",
                "schema_id": "lifeworld.world-data-shard",
                "operations": [],
            }
        )
    )
    catalog = pack / "catalog.json"
    catalog.write_text(json.dumps(catalog_value()))
    (pack / "manifest.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.world-data-pack",
                "engine_version": "lifeworld-v2.7",
                "pack_id": "common-life",
                "version": "0.1.0",
                "generated_at": "2026-10-18T00:00:00+08:00",
                "regions": ["hailan-xihe"],
                "domains": ["common"],
                "license": {"id": "test"},
                "default_provenance": {
                    "source_id": "test:common-life",
                    "data_mode": "synthetic",
                },
                "shards": [
                    {
                        "path": shard.name,
                        "sha256": hashlib.sha256(shard.read_bytes()).hexdigest(),
                    }
                ],
                "catalog": {
                    "path": catalog.name,
                    "sha256": hashlib.sha256(catalog.read_bytes()).hexdigest(),
                },
            }
        )
    )
    monkeypatch.setenv("LIFEWORLD_WORLD_DATA_ROOT", str(root))
    return pack


def test_shared_vocabulary_is_data_owned_and_resolves_typed_references(
    tmp_path, monkeypatch
):
    make_pack(tmp_path, monkeypatch)
    refs, entries = collect_shared([{"ref": "world-data://common-life@0.1.0"}])

    assert (
        resolve({"$ref": "shared.life.currency.cny", "kind": "term"}, refs)
        == "life.currency.cny"
    )
    assert entries[0]["source"] == "world-data://common-life@0.1.0"
    with pytest.raises(AppPackageError, match="duplicate"):
        collect_shared([{"ref": "world-data://common-life@0.1.0"}], refs)
    with pytest.raises(AppPackageError, match="expected place"):
        resolve({"$ref": "shared.life.currency.cny", "kind": "place"}, refs)


def test_authoring_catalog_lists_current_base_entities_without_private_data():
    catalog = content_catalog(ROOT / "packages")

    assert any(
        row["ref"] == "world-data://xihe-minitown@1.3.0" for row in catalog["packs"]
    )
    assert any(
        row["collection"] == "products"
        and row["record"].get("product_id") == "product:xihe:001"
        for row in catalog["entities"]
    )
    assert all(row["collection"] != "payment_accounts" for row in catalog["entities"])


def test_catalog_closed_contract_rejects_ambiguous_aliases(tmp_path, monkeypatch):
    pack = make_pack(tmp_path, monkeypatch)
    raw = json.loads((pack / "catalog.json").read_text())
    raw["references"]["currency.cny"] = {
        "label": "Wrong",
        "kind": "place",
        "value": "somewhere",
    }

    with pytest.raises(AppPackageError, match="collide"):
        validate_catalog(raw)
