import json
import shutil
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package import compile_task_package, load_engine_bundle
from lifeworld.task_package.content_packages import (
    geography_package_catalog,
    resolve_content_package,
)
from lifeworld.task_package.preflight import check_task

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "packages/task/living-calendar-reconcile-personal-life"


def task_copy(tmp_path):
    target = tmp_path / "task"
    shutil.copytree(TASK, target)
    return target


def test_geography_catalog_exposes_immutable_selection_and_source_posture():
    catalog = geography_package_catalog()
    rows = {row["ref"]: row for row in catalog["packages"]}
    synthetic = rows["geography://xihe-minitown@1.3.0"]
    observed = rows["geography://shanghai-xujiahui@1.0.0"]

    assert synthetic["mode"] == "synthetic"
    assert synthetic["city"]["name"] == "海岚市"
    assert synthetic["counts"]["places"] == 51
    assert synthetic["selection"]["content_digest"] == synthetic["content_digest"]
    assert observed["mode"] == "hybrid"
    assert observed["provenance"]["source_license"] == "ODbL-1.0"
    assert observed["counts"]["buildings"] >= 1_000
    assert observed["source_files"] == {"notes": True, "snapshot_manifest": True}


def test_task_requires_an_explicit_geography_package(tmp_path):
    root = task_copy(tmp_path)
    manifest_path = root / "task.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.pop("geography")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False))

    report = check_task(root)

    assert any(
        issue["path"] == "task.json/geography"
        and "Expected an object" in issue["message"]
        for issue in report["issues"]
    )


def test_task_geography_digest_must_match_the_selected_package(tmp_path):
    root = task_copy(tmp_path)
    manifest_path = root / "task.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["geography"]["content_digest"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False))

    with pytest.raises(AppPackageError, match="content_digest"):
        compile_task_package(root)


def test_engine_bundle_round_trip_keeps_the_selected_geography(tmp_path):
    selected = resolve_content_package(
        "geography://xihe-minitown@1.3.0", expected_kind="geography"
    )
    task = compile_task_package(TASK)
    assert task.geography == selected.lock_dict()

    bundles = task.materialize(tmp_path / "materialized")
    loaded = load_engine_bundle(bundles.engine)

    assert loaded.geography == task.geography
    assert loaded.geography_packages[0].content_digest == selected.content_digest
    assert (bundles.engine / "geography/xihe-minitown/1.3.0/geography.json").is_file()
