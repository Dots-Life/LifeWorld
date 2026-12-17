"""Small author samples use the same publisher without altering shared releases."""

import json
from pathlib import Path

import pytest

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.datasets.artifacts import publish_dataset
from lifeworld.datasets.schema import DatasetError
from lifeworld.plugins.packaging import PackageBuildError
from lifeworld.plugins.preview_data import prepare_preview_data

ROOT = Path(__file__).resolve().parents[1]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def dataset(source, *, dataset_id="catalog", title="sample"):
    manifest = {
        "schema_id": "lifeworld.dataset",
        "engine_version": ENGINE_VERSION,
        "dataset_id": dataset_id,
        "revision": "r1",
        "tables": {
            "products": {
                "source": "products.jsonl",
                "primary_key": "id",
                "schema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "title": {"type": "string"},
                    },
                    "required": ["id", "title"],
                    "additionalProperties": False,
                },
            }
        },
    }
    write(source / "dataset.json", manifest)
    write(source / "products.jsonl", {"id": "one", "title": title})
    return manifest


def overlay(path, *, key="one", title="opening"):
    value = {
        "schema_id": "lifeworld.task-data-overlay",
        "engine_version": ENGINE_VERSION,
        "operations": [
            {
                "dataset_id": "catalog",
                "table": "products",
                "operation": "update",
                "key": key,
                "data": {"title": title},
                "expected_revision": 0,
            }
        ],
    }
    write(path, value)
    return value


def test_samples_are_separate_immutable_artifacts_and_private_world_keeps_other_data(
    tmp_path, monkeypatch
):
    shared_source = tmp_path / "shared-source"
    dataset(shared_source, title="formal")
    shared = publish_dataset(shared_source, tmp_path / "formal")
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "formal"))
    before = (shared.root / "data.sqlite").read_bytes()
    project = tmp_path / "author"
    source = project / "data/catalog"
    dataset(source)
    build = tmp_path / "build"
    build.mkdir()
    result = prepare_preview_data(project, build, dataset_sources=(source,), overlay_sources=())
    assert result.bindings == {
        "dataset://catalog@r1": str(build / "sample-data/catalog/r1")
    }
    assert result.summary()["datasets"][0]["tables"] == {"products": 1}
    assert (shared.root / "data.sqlite").read_bytes() == before
    registry = build / "registry"
    world_file = registry / "world/lifeworld-cn/2026.09.1/package.json"
    world = json.loads(
        (ROOT / "packages/world/lifeworld-cn/2026.09.1/package.json").read_text()
    )
    world["datasets"] = [
        {"ref": "dataset://catalog@formal"},
        {"ref": "dataset://unrelated@old"},
    ]
    write(world_file, world)
    task = {"world": {"ref": "world://lifeworld-cn@2026.09.1"}}
    result.apply(build / "task-source", registry, task)
    assert json.loads(world_file.read_text())["datasets"] == [
        {"ref": "dataset://catalog@r1"},
        {"ref": "dataset://unrelated@old"},
    ]
    assert world["datasets"][0]["ref"].endswith("@formal")
    dataset(source, title="another author sample")
    build2 = tmp_path / "build2"
    build2.mkdir()
    second = prepare_preview_data(project, build2, dataset_sources=(source,), overlay_sources=())
    assert (
        second.artifacts["catalog"].source_digest
        != result.artifacts["catalog"].source_digest
    )
    assert (shared.root / "data.sqlite").read_bytes() == before


def test_sample_overlay_appends_to_template_without_editing_source(tmp_path):
    project = tmp_path / "author"
    sample = overlay(project / "scenario-overlay.json", key="sample")
    build = tmp_path / "build"
    build.mkdir()
    result = prepare_preview_data(project, build, dataset_sources=(), overlay_sources=(project / "scenario-overlay.json",))
    task_source = build / "task-source"
    initial = overlay(task_source / "original.json", key="existing")
    task = {"data_overlay": "original.json"}
    result.apply(task_source, build / "registry", task)
    assert (
        json.loads((task_source / task["data_overlay"]).read_text())["operations"]
        == initial["operations"] + sample["operations"]
    )
    assert json.loads((task_source / "original.json").read_text()) == initial
    assert result.summary() == {"datasets": [], "overlay_operations": 1}


@pytest.mark.parametrize(
    "bad", ["missing_manifest", "id_mismatch", "wrong_schema", "bad_row"]
)
def test_bad_samples_fail_with_an_owned_error(tmp_path, bad):
    project = tmp_path / "author"
    source = project / "data/catalog"
    manifest = dataset(source)
    if bad == "missing_manifest":
        (source / "dataset.json").unlink()
    elif bad == "id_mismatch":
        manifest["dataset_id"] = "another"
        write(source / "dataset.json", manifest)
    elif bad == "wrong_schema":
        manifest["unexpected"] = True
        write(source / "dataset.json", manifest)
    else:
        write(source / "products.jsonl", {"id": "one", "title": 42})
    output = tmp_path / "build"
    output.mkdir()
    with pytest.raises((PackageBuildError, DatasetError)):
        prepare_preview_data(project, output, dataset_sources=(source,), overlay_sources=())


def test_data_inputs_must_be_explicit(tmp_path):
    assert prepare_preview_data(tmp_path, tmp_path / "build", dataset_sources=(), overlay_sources=()).bindings == {}
    with pytest.raises(PackageBuildError, match="explicitly"):
        prepare_preview_data(tmp_path, tmp_path / "build")


def test_sample_adds_transitive_formal_dependencies_and_rejects_revision_conflicts(
    tmp_path, monkeypatch
):
    formal = tmp_path / "formal"
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(formal))
    upstream = tmp_path / "upstream"
    dataset(upstream, dataset_id="upstream")
    a = publish_dataset(upstream, formal)
    middle = tmp_path / "middle"
    manifest = dataset(middle, dataset_id="middle")
    manifest["dependencies"] = [{"ref": a.ref, "artifact_digest": a.artifact_digest}]
    write(middle / "dataset.json", manifest)
    b = publish_dataset(middle, formal)
    project = tmp_path / "author"
    source = project / "data/catalog"
    manifest = dataset(source)
    manifest["dependencies"] = [{"ref": b.ref, "artifact_digest": b.artifact_digest}]
    write(source / "dataset.json", manifest)
    build = tmp_path / "build"
    build.mkdir()
    result = prepare_preview_data(project, build, dataset_sources=(source,), overlay_sources=())
    assert set(result.dependencies) == {a.ref, b.ref}
    registry = build / "registry"
    world_file = registry / "world/lifeworld-cn/2026.09.1/package.json"
    world = json.loads(
        (ROOT / "packages/world/lifeworld-cn/2026.09.1/package.json").read_text()
    )
    world["datasets"] = []
    write(world_file, world)
    task = {"world": {"ref": "world://lifeworld-cn@2026.09.1"}}
    result.apply(build / "task-source", registry, task)
    assert {row["ref"] for row in json.loads(world_file.read_text())["datasets"]} == {
        a.ref,
        b.ref,
        "dataset://catalog@r1",
    }
    world["datasets"] = [{"ref": "dataset://upstream@other"}]
    write(world_file, world)
    with pytest.raises(PackageBuildError, match="conflicts with selected"):
        result.apply(build / "task-source", registry, task)
