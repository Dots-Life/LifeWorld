import json
import shutil
from pathlib import Path

import pytest

from lifeworld.task_package import (
    compile_task_package,
    build_task_world,
    load_engine_bundle,
)
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.server.service import WorldMCPService
from lifeworld.verifier.record_contract import RecordSelectionError
from lifeworld.verifier.record_projection import project_record_truths, project_one

ROOT = Path(__file__).resolve().parents[1]


def selector(field="status", at="current", **overrides):
    return {
        "source": {"kind": "package", "instance_id": "east", "record_type": "orders"},
        "where": {"order_id": {"opening": {"step": "booking", "pointer": "/order_id"}}},
        "reducer": "value",
        "field": field,
        "at": at,
        **overrides,
    }


def evaluation(task_id, queries):
    return {
        "schema_id": "lifeworld.verifier-evaluation",
        "truths": [
            {"id": key, "record": value, "required": False}
            for key, value in queries.items()
        ],
        "components": [
            {
                "id": "business",
                "description": "Original order completed",
                "maximum": 1,
                "items": [
                    {
                        "id": "complete",
                        "method": "binary",
                        "points": 1,
                        "description": "Original order completed",
                        "condition": {
                            "op": "eq",
                            "args": [{"truth": "status"}, {"literal": "ready"}],
                        },
                    }
                ],
            }
        ],
        "rules": [],
        "aggregation": {
            "component_method": "sum",
            "rule_order": "declared",
            "normalization": {"method": "divide", "divisor": 1, "clamp": [0, 1]},
        },
    }


def test_file_evidence_checks_exact_scope_and_bytes_instead_of_package_claim(tmp_path):
    from lifeworld.core.world import World
    from lifeworld.plugins.runtime import install_plugin
    from worldengine_sdk import Plugin, PluginError

    world = World(seed=29)
    store = ScopedDocumentStore(tmp_path / "files")
    world.ctx.documents = store
    plugin = Plugin()

    @plugin.command("archive.save")
    def save(ctx, request):
        with ctx.transaction() as tx:
            f = ctx.files.put(
                "证明.txt", request.payload["text"].encode(), "text/plain"
            )
            if request.payload.get("fail"):
                raise PluginError("rejected", "资料需复核")
            return tx.finish(f)

    service = install_plugin(world, plugin, package_id="issuer")
    file = service.command(
        "archive.save", {"text": "第一版"}, actor_id="organization:issuer"
    )
    query = selector(
        source=dict(kind="files", owner_id="organization:issuer", app_id="issuer"),
        where={"document_id": file["document_id"]},
        reducer="single",
        field="digest",
    )
    assert project_one(world, query, "wang_ning")["value"] == file["digest"]
    wrong = dict(
        query, source=dict(kind="files", owner_id="wang_ning", app_id="issuer")
    )
    assert project_one(world, wrong, "wang_ning")["value"] is None
    with pytest.raises(PluginError):
        service.command(
            "archive.save",
            {"text": "拒绝的版本", "fail": True},
            actor_id="organization:issuer",
        )
    assert (
        len(store.evidence_records(owner_id="organization:issuer", app_id="issuer"))
        == 1
    )
    world.restore(world.snapshot())
    assert project_one(world, query, "wang_ning")["value"] == file["digest"]
    path = store.blob_root / file["digest"].removeprefix("sha256:")
    path.write_bytes(b"changed outside the host")
    with pytest.raises(RecordSelectionError, match="stored bytes"):
        project_one(world, query, "wang_ning")


def test_declared_array_fields_can_be_selected_without_bypassing_item_schema():
    from lifeworld.verifier.record_projection import _schema_field
    from lifeworld.verifier.record_contract import read_path

    schema = dict(
        type="object",
        properties={
            "entries": dict(
                type="array",
                maxItems=3,
                items=dict(type="object", properties={"amount": dict(type="integer")}),
            )
        },
    )
    assert _schema_field(schema, "/entries/1/amount") == {"type": "integer"}
    assert (
        read_path({"entries": [{"amount": 100}, {"amount": -100}]}, "/entries/1/amount")
        == -100
    )
    for path in [
        "/entries/1/undeclared",
        "/entries/3/amount",
        "/entries/-1/amount",
        "/entries/01/amount",
        "/entries/１/amount",
    ]:
        with pytest.raises(RecordSelectionError, match="undeclared"):
            _schema_field(schema, path)
    with pytest.raises(RecordSelectionError):
        read_path({"entries": []}, "/entries/0/amount")
