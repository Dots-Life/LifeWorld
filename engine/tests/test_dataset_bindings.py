"""Pinned sample datasets compose with published data without replacing its root."""

from copy import deepcopy
from dataclasses import replace
import json
import os
import subprocess
import sys

import pytest

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.datasets.artifacts import (
    canonical,
    dataset_bindings,
    publish_dataset,
    resolve_dataset,
)
from lifeworld.datasets.plan import resolve_data_plan, validate_data_plan
from lifeworld.datasets.schema import DatasetError


def make_source(
    root, dataset_id="people", *, label="formal", dependency=None, parent="one"
):
    source = root / dataset_id / "r1"
    source.mkdir(parents=True, exist_ok=True)
    properties = {"record_id": {"type": "string"}, "label": {"type": "string"}}
    row = {"record_id": "one", "label": label}
    table = {
        "source": "records.jsonl",
        "primary_key": "record_id",
        "schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }
    dependencies = []
    if dependency is not None:
        properties["parent_id"] = {"type": "string"}
        table["schema"]["required"].append("parent_id")
        row["parent_id"] = parent
        table["foreign_keys"] = [
            {
                "fields": ["parent_id"],
                "table": "records",
                "target_fields": ["record_id"],
                "dataset_ref": dependency.ref,
            }
        ]
        dependencies = [
            {"ref": dependency.ref, "artifact_digest": dependency.artifact_digest}
        ]
    (source / "dataset.json").write_text(
        canonical(
            {
                "schema_id": "lifeworld.dataset",
                "engine_version": ENGINE_VERSION,
                "dataset_id": dataset_id,
                "revision": "r1",
                "tables": {"records": table},
                "dependencies": dependencies,
            }
        )
        + "\n"
    )
    (source / "records.jsonl").write_text(canonical(row) + "\n")
    return source


def stored_label(artifact):
    with artifact.connect() as database:
        return json.loads(
            database.execute("SELECT data FROM table_0 WHERE key='one'").fetchone()[0]
        )["label"]


@pytest.fixture(autouse=True)
def clean_bindings(monkeypatch):
    monkeypatch.delenv("LIFEWORLD_DATASET_BINDINGS", raising=False)
    monkeypatch.delenv("LIFEWORLD_DATASET_SOURCE_ROOT", raising=False)
    monkeypatch.delenv("LIFEWORLD_DATASET_READER_GID", raising=False)


def test_two_process_environments_pin_distinct_samples_and_keep_default_data(tmp_path):
    formal_root = tmp_path / "formal"
    formal = publish_dataset(make_source(tmp_path / "formal-src"), formal_root)
    common = publish_dataset(
        make_source(tmp_path / "formal-src", "common"), formal_root
    )
    samples = [
        publish_dataset(
            make_source(tmp_path / f"src-{i}", label=f"sample-{i}"),
            tmp_path / f"sample-{i}",
        )
        for i in (1, 2)
    ]
    script = """
import json
from pathlib import Path
from lifeworld.datasets.artifacts import resolve_dataset
from lifeworld.datasets.plan import resolve_data_plan,validate_data_plan
plan=resolve_data_plan([{'ref':'dataset://people@r1'},{'ref':'dataset://common@r1'}],{},[],source_root=Path('/tmp/no-dataset-source-registry'))
assert validate_data_plan(plan)==plan
sample=resolve_dataset('dataset://people@r1')
common=resolve_dataset('dataset://common@r1')
with sample.connect() as db: label=json.loads(db.execute('SELECT data FROM table_0').fetchone()[0])['label']
print(json.dumps({'locks':plan['datasets'],'label':label,'common':common.lock()}))
"""
    results = []
    for sample in samples:
        environment = {
            **os.environ,
            "LIFEWORLD_DATASET_ROOT": str(formal_root),
            "LIFEWORLD_DATASET_BINDINGS": json.dumps({sample.ref: str(sample.root)}),
        }
        completed = subprocess.run(
            [sys.executable, "-c", script],
            env=environment,
            text=True,
            capture_output=True,
            check=True,
        )
        results.append(json.loads(completed.stdout))
    assert [result["label"] for result in results] == ["sample-1", "sample-2"]
    assert all(result["common"] == common.lock() for result in results)
    assert results[0]["locks"] != results[1]["locks"]
    assert stored_label(resolve_dataset(formal.ref, root=formal_root)) == "formal"
    assert resolve_dataset(formal.ref, root=formal_root).lock() == formal.lock()


def test_explicit_root_ignores_bindings_even_when_environment_is_invalid(
    tmp_path, monkeypatch
):
    formal = publish_dataset(make_source(tmp_path / "src"), tmp_path / "formal")
    monkeypatch.setenv("LIFEWORLD_DATASET_BINDINGS", "not JSON")
    assert resolve_dataset(formal.ref, root=tmp_path / "formal").lock() == formal.lock()
    with pytest.raises(DatasetError, match="invalid_json"):
        resolve_dataset(formal.ref)


@pytest.mark.parametrize(
    "setting,code",
    [
        ("", "invalid_json"),
        ("[]", "invalid_bindings"),
        ("null", "invalid_bindings"),
        ('{"dataset://people@r1":"/tmp","dataset://people@r1":"/tmp"}', "invalid_json"),
        ('{"people":"/tmp"}', "invalid_reference"),
        ('{"dataset://people@r1":"relative"}', "invalid_binding_path"),
        ('{"dataset://people@r1":null}', "invalid_binding_path"),
        ('{"dataset://people@r1":false}', "invalid_binding_path"),
        ('{"dataset://people@r1":"/tmp/../other"}', "invalid_binding_path"),
    ],
)
def test_binding_configuration_is_strict(monkeypatch, setting, code):
    monkeypatch.setenv("LIFEWORLD_DATASET_BINDINGS", setting)
    with pytest.raises(DatasetError, match=code):
        dataset_bindings()


def test_missing_or_wrong_binding_never_uses_same_ref_default(tmp_path, monkeypatch):
    formal = publish_dataset(make_source(tmp_path / "formal-src"), tmp_path / "formal")
    other = publish_dataset(
        make_source(tmp_path / "other-src", "other"), tmp_path / "sample"
    )
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "formal"))
    for location, code in [
        (tmp_path / "missing", "artifact_unavailable"),
        (other.root, "identity_mismatch"),
        (other.root / "artifact.json", "artifact_unavailable"),
    ]:
        monkeypatch.setenv(
            "LIFEWORLD_DATASET_BINDINGS", json.dumps({formal.ref: str(location)})
        )
        with pytest.raises(DatasetError, match=code):
            resolve_dataset(formal.ref)
    monkeypatch.setenv(
        "LIFEWORLD_DATASET_BINDINGS", json.dumps({formal.ref: str(formal.root)})
    )
    with pytest.raises(DatasetError, match="invalid_digest"):
        resolve_dataset(formal.ref, expected_digest="bad")
    with pytest.raises(DatasetError, match="artifact_digest_mismatch"):
        resolve_dataset(formal.ref, expected_digest="0" * 64)
    assert dataset_bindings() == {formal.ref: formal.root}


def test_bound_artifact_precedes_conflicting_source_and_preserves_plan_lock(
    tmp_path, monkeypatch
):
    formal_source = make_source(tmp_path / "registry" / "data", label="formal-source")
    sample = publish_dataset(
        make_source(tmp_path / "sample-src", label="sample"), tmp_path / "sample"
    )
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "formal"))
    monkeypatch.setenv(
        "LIFEWORLD_DATASET_BINDINGS", json.dumps({sample.ref: str(sample.root)})
    )
    (formal_source / "dataset.json").write_text(
        "invalid source must not shadow exact binding"
    )
    plan = resolve_data_plan(
        [{"ref": sample.ref}], {}, [], source_root=tmp_path / "registry"
    )
    assert plan["datasets"] == [sample.lock()]
    assert str(sample.root) not in json.dumps(plan)
    assert validate_data_plan(plan) == plan
    alternate = publish_dataset(
        make_source(tmp_path / "alternate-src", label="different"),
        tmp_path / "alternate",
    )
    monkeypatch.setenv(
        "LIFEWORLD_DATASET_BINDINGS", json.dumps({sample.ref: str(alternate.root)})
    )
    with pytest.raises(DatasetError, match="artifact_digest_mismatch"):
        validate_data_plan(plan)


def test_cross_root_dependencies_keep_real_fk_validation_and_world_selection(
    tmp_path, monkeypatch
):
    people = publish_dataset(make_source(tmp_path / "formal-src"), tmp_path / "formal")
    source = make_source(tmp_path / "sample-src", "cases", dependency=people)
    cases = publish_dataset(
        source, tmp_path / "sample", dependency_artifacts={people.ref: people}
    )
    reports_source = make_source(
        tmp_path / "registry" / "data", "reports", dependency=cases
    )
    # A dependency resolver can pass its complete available inventory. Only the
    # manifest's declared references become dependencies of the published data.
    reports = publish_dataset(
        reports_source,
        tmp_path / "reports",
        dependency_artifacts={people.ref: people, cases.ref: cases},
    )
    assert reports.manifest["dependencies"] == [
        {"ref": cases.ref, "artifact_digest": cases.artifact_digest}
    ]
    bad = make_source(tmp_path / "bad-src", "bad", dependency=people, parent="missing")
    with pytest.raises(DatasetError, match="foreign_key_violation"):
        publish_dataset(
            bad, tmp_path / "sample", dependency_artifacts={people.ref: people}
        )
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "formal"))
    monkeypatch.setenv(
        "LIFEWORLD_DATASET_BINDINGS", json.dumps({cases.ref: str(cases.root)})
    )
    declarations = [{"ref": reports.ref}, {"ref": cases.ref}, {"ref": people.ref}]
    plan = resolve_data_plan(declarations, {}, [], source_root=tmp_path / "registry")
    assert validate_data_plan(plan) == plan
    assert {row["ref"] for row in plan["datasets"]} == {
        people.ref,
        cases.ref,
        reports.ref,
    }
    assert resolve_dataset(reports.ref).lock() == reports.lock()
    with pytest.raises(DatasetError, match="dataset_dependency_mismatch"):
        resolve_data_plan(declarations[:-1], {}, [], source_root=tmp_path / "registry")
    alternative = publish_dataset(
        make_source(tmp_path / "alternate", label="different"), tmp_path / "other"
    )
    monkeypatch.setenv(
        "LIFEWORLD_DATASET_BINDINGS",
        json.dumps({cases.ref: str(cases.root), people.ref: str(alternative.root)}),
    )
    with pytest.raises(DatasetError, match="dataset_dependency_mismatch"):
        resolve_data_plan(
            [{"ref": cases.ref}, {"ref": people.ref}],
            {},
            [],
            source_root=tmp_path / "registry",
        )


@pytest.mark.parametrize(
    "fault,code",
    [
        ("identity", "identity_mismatch"),
        ("digest", "artifact_digest_mismatch"),
        ("invalid_digest", "invalid_digest"),
        ("actual_bytes", "database_digest_mismatch"),
        ("type", "invalid_dependency_artifact"),
    ],
)
def test_supplied_dependencies_are_verified_even_for_cached_publication(
    tmp_path, fault, code
):
    dependency = publish_dataset(make_source(tmp_path / "src"), tmp_path / "formal")
    source = make_source(tmp_path / "sample-src", "cases", dependency=dependency)
    original = publish_dataset(
        source, tmp_path / "sample", dependency_artifacts={dependency.ref: dependency}
    )
    supplied = dependency
    if fault == "identity":
        manifest = deepcopy(dependency.manifest)
        manifest["ref"] = "dataset://other@r1"
        supplied = replace(dependency, manifest=manifest)
    elif fault == "digest":
        supplied = replace(dependency, artifact_digest="0" * 64)
    elif fault == "invalid_digest":
        supplied = replace(dependency, artifact_digest="bad")
    elif fault == "actual_bytes":
        with (dependency.root / "data.sqlite").open("ab") as database:
            database.write(b"modified")
    elif fault == "type":
        supplied = str(dependency.root)
    with pytest.raises(DatasetError, match=code):
        publish_dataset(
            source, tmp_path / "sample", dependency_artifacts={dependency.ref: supplied}
        )
    assert original.root.is_dir()
