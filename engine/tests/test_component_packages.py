"""Component sources pass the same portable Task build as other software."""

import json
from pathlib import Path
import shutil

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.events import ENGINE_VERSION
from lifeworld.plugins.submission import source_metadata
from lifeworld.task_package.compiler import load_engine_bundle
from lifeworld.task_package.world_builder import build_task_world
from tests.software_task_fixture import compile_software_task
from tests.test_instance_templates import write

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def component_source(tmp_path):
    root = tmp_path / "component"
    write(
        root / "worldengine.json",
        dict(
            schema_id="lifeworld.python-package",
            engine_version=ENGINE_VERSION,
            package_id="supply-store",
            release_id="supply-store-v1",
            display_name="物料存储组件",
            version="1.0",
            kind="component",
            entrypoint="supply_store:create",
            templates="templates.json",
            initialization_contracts={
                "stock.opening": {
                    "contributors": ["person"],
                    "input_schema": {
                        "type": "object",
                        "properties": {"quantity": {"type": "integer", "minimum": 0}},
                        "required": ["quantity"],
                        "additionalProperties": False,
                    },
                }
            },
        ),
    )
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires=["setuptools>=65", "wheel"]\nbuild-backend="setuptools.build_meta"\n[project]\nname="supply-store"\nversion="1.0"\n[tool.setuptools.packages.find]\nwhere=["src"]\n'
    )
    (root / "SUBMISSION.md").write_text("物料存储组件及容量校验。\n")
    write(
        root / "templates.json",
        dict(
            schema_id="lifeworld.instance-templates",
            engine_version=ENGINE_VERSION,
            templates={
                "standard": {
                    "parameters": {
                        "type": "object",
                        "properties": {"quantity": {"type": "integer", "minimum": 0}},
                        "required": ["quantity"],
                        "additionalProperties": False,
                    },
                    "body": {
                        "initial_facts": {
                            "opening-paper": {
                                "contract": "stock.opening",
                                "payload": {"quantity": {"$param": "quantity"}},
                            }
                        }
                    },
                }
            },
        ),
    )
    code = root / "src/supply_store/__init__.py"
    code.parent.mkdir(parents=True)
    code.write_text("""from worldengine_sdk import Plugin, PluginError

ROW = {"type": "object", "properties": {"quantity": {"type": "integer", "minimum": 0}}, "required": ["quantity"], "additionalProperties": False}

def create():
    plugin = Plugin().record("stock", ROW)

    @plugin.initialize()
    def initialize(ctx):
        with ctx.transaction() as tx:
            for fact in ctx.initial_facts("stock.opening"):
                if fact["source"]["ref"] != ctx.binding["actor_id"]:
                    raise PluginError("stock_owner_mismatch", "物料归属不符")
                tx.records.insert("stock", "paper", fact["payload"])
                tx.accept_initial_fact(fact["fact_id"])
            return tx.finish()

    @plugin.command("stock.use", input_schema=ROW, output_schema=ROW)
    def use(ctx, request):
        with ctx.transaction() as tx:
            row = tx.records.get("stock", "paper")
            left = row.data["quantity"] - request.payload["quantity"]
            if left < 0:
                raise PluginError("insufficient_stock", "库存不足")
            tx.records.update("stock", "paper", {"quantity": left}, expected_revision=row.revision)
            return tx.finish({"quantity": left})

    return plugin
""")
    return root


def test_component_metadata_has_its_own_pinned_reference(component_source):
    metadata = source_metadata(component_source)
    assert metadata["components"] == [
        {"kind": "component", "ref": "component://supply-store@1.0"}
    ]
    assert not (component_source / "organization.json").exists()
