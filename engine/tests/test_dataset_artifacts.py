"""Real dataset publication: integrity, indexed reads and business constraints."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tracemalloc

import pytest

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.datasets import artifacts
from lifeworld.datasets.artifacts import (
    canonical,
    load_artifact,
    publish_dataset,
    resolve_dataset,
)
from lifeworld.datasets.schema import (
    DatasetError,
    sqlite_expression,
    validate_record,
    validate_table,
)


def table(properties=None, **extra):
    properties = {
        "record_id": {"type": "string"},
        "organization_id": {"type": "string"},
        **(properties or {}),
    }
    return {
        "source": "rows.jsonl",
        "primary_key": "record_id",
        "schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
        "partition_by": ["organization_id"],
        "indexes": [["organization_id"]],
        **extra,
    }


def source(root, tables, rows, *, dataset_id="sample", dependencies=None, assets=None):
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_id": "lifeworld.dataset",
        "engine_version": ENGINE_VERSION,
        "dataset_id": dataset_id,
        "revision": "release-1",
        "tables": deepcopy(tables),
        "dependencies": dependencies or [],
        "assets": assets or {},
    }
    for name in tables:
        manifest["tables"][name]["source"] = f"{name}.jsonl"
        (root / f"{name}.jsonl").write_text(
            "".join(canonical(row) + "\n" for row in rows[name])
        )
    (root / "dataset.json").write_text(canonical(manifest) + "\n")
    return root


def row(key="one", **extra):
    return {"record_id": key, "organization_id": "clinic", **extra}


def test_publish_lock_readonly_index_and_cache(tmp_path, monkeypatch):
    src = source(
        tmp_path / "source",
        {"patients": table({"name": {"type": "string"}})},
        {"patients": [row(str(i), name=f"患者{i}") for i in range(40)]},
    )
    result = publish_dataset(src, tmp_path / "published")
    assert (
        resolve_dataset(
            result.ref, tmp_path / "published", result.artifact_digest
        ).lock()
        == result.lock()
    )
    with result.connect() as db:
        query = f"SELECT key FROM table_0 WHERE {sqlite_expression('organization_id')}=? AND key>? ORDER BY key LIMIT 5"
        assert len(db.execute(query, ("clinic", "2")).fetchall()) == 5
        plan = db.execute("EXPLAIN QUERY PLAN " + query, ("clinic", "2")).fetchall()
        assert "USING INDEX index_0_0" in str(plan)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM table_0")
    monkeypatch.setattr(
        artifacts, "_build", lambda *_: pytest.fail("cache rebuilt immutable SQLite")
    )
    assert (
        publish_dataset(src, tmp_path / "published").artifact_digest
        == result.artifact_digest
    )
    with (src / "patients.jsonl").open("a") as file:
        file.write(canonical(row("new", name="新患者")) + "\n")
    with pytest.raises(DatasetError, match="revision_conflict"):
        publish_dataset(src, tmp_path / "published")


def test_parallel_publish_and_relocated_artifact_are_identical(tmp_path):
    src = source(tmp_path / "source", {"people": table()}, {"people": [row()]})
    with ThreadPoolExecutor(max_workers=4) as pool:
        outputs = list(
            pool.map(lambda _: publish_dataset(src, tmp_path / "out"), range(4))
        )
    assert len({x.artifact_digest for x in outputs}) == 1
    independently = publish_dataset(src, tmp_path / "other")
    assert independently.artifact_digest == outputs[0].artifact_digest
    shutil.copytree(outputs[0].root, tmp_path / "moved")
    loaded = load_artifact(tmp_path / "moved", outputs[0].artifact_digest)
    with loaded.connect() as db:
        assert json.loads(db.execute("SELECT data FROM table_0").fetchone()[0]) == row()


@pytest.mark.parametrize("violation", ["primary", "unique", "foreign"])
def test_key_unique_and_foreign_constraints_reject_real_rows(tmp_path, violation):
    people = table({"email": {"type": "string"}}, unique=[["email"]])
    cases = table(
        {"patient_id": {"type": "string"}},
        foreign_keys=[
            {
                "fields": ["patient_id"],
                "table": "people",
                "target_fields": ["record_id"],
            }
        ],
    )
    people_rows = [row("p1", email="one@example.test")]
    if violation == "primary":
        people_rows.append(row("p1", email="two@example.test"))
    if violation == "unique":
        people_rows.append(row("p2", email="one@example.test"))
    src = source(
        tmp_path / "source",
        {"people": people, "cases": cases},
        {
            "people": people_rows,
            "cases": [
                row("case", patient_id="absent" if violation == "foreign" else "p1")
            ],
        },
    )
    with pytest.raises(
        DatasetError,
        match="foreign_key_violation"
        if violation == "foreign"
        else "duplicate_key_or_unique",
    ):
        publish_dataset(src, tmp_path / "out")
    assert not (tmp_path / "out" / "sample" / "release-1").exists()
    assert not list((tmp_path / "out").rglob(".publish-*"))


def test_cross_dataset_foreign_key_requires_pinned_dependency(tmp_path):
    people = publish_dataset(
        source(
            tmp_path / "people",
            {"people": table()},
            {"people": [row("p1")]},
            dataset_id="people",
        ),
        tmp_path / "out",
    )
    cases = table(
        {"patient_id": {"type": "string"}},
        foreign_keys=[
            {
                "fields": ["patient_id"],
                "table": "people",
                "target_fields": ["record_id"],
                "dataset_ref": people.ref,
            }
        ],
    )
    src = source(
        tmp_path / "cases",
        {"cases": cases},
        {"cases": [row("case", patient_id="p1")]},
        dataset_id="cases",
        dependencies=[{"ref": people.ref, "artifact_digest": people.artifact_digest}],
    )
    artifact = publish_dataset(src, tmp_path / "out")
    assert artifact.tables["cases"]["row_count"] == 1
    other = source(
        tmp_path / "missing",
        {"cases": cases},
        {"cases": [row("case", patient_id="p1")]},
        dataset_id="missing",
    )
    with pytest.raises(DatasetError, match="undeclared_dependency"):
        publish_dataset(other, tmp_path / "out")


@pytest.mark.parametrize(
    "bad,code",
    [
        ({"status": "unknown"}, "invalid_enum"),
        ({"age": -1}, "out_of_range"),
        ({"day": "2026-02-30"}, "invalid_format"),
        ({"start": "2026-09-07T10:00:00"}, "invalid_format"),
        ({"end": "2026-09-07T01:00:00Z"}, "business_constraint"),
        ({"record_id": ""}, "invalid_primary_key"),
        ({"extra": "unsupported"}, "unknown_fields"),
    ],
)
def test_declared_field_time_enum_and_business_rules(bad, code):
    definition = table(
        {
            "status": {"type": "string", "enum": ["ready", "pending"]},
            "age": {"type": "integer", "minimum": 0},
            "day": {"type": "string", "format": "date"},
            "start": {"type": "string", "format": "date-time"},
            "end": {"type": "string", "format": "date-time"},
        },
        constraints=[{"left": "start", "op": "le", "right_field": "end"}],
    )
    valid = row(
        status="ready",
        age=30,
        day="2026-09-07",
        start="2026-09-07T10:00:00+08:00",
        end="2026-09-07T03:00:00Z",
    )
    validate_table(definition)
    validate_record(valid, definition)
    with pytest.raises(DatasetError, match=code):
        validate_record({**valid, **bad}, definition)


@pytest.mark.parametrize("keyword", ["oneOf", "$ref", "pattern", "format"])
def test_unsupported_json_schema_claims_are_errors(keyword):
    definition = table()
    definition["schema"]["properties"]["record_id"][keyword] = "unsupported"
    with pytest.raises(DatasetError, match="unknown_schema_field|unsupported_format"):
        validate_table(definition)


def test_assets_and_artifact_hashes_are_verified(tmp_path):
    blob = b"patient supplied attachment\n"
    sha = hashlib.sha256(blob).hexdigest()
    src = source(
        tmp_path / "source",
        {
            "records": table(
                {"attachment": {"type": "string"}},
                asset_refs=[{"path": "/attachment", "cardinality": "one"}],
            )
        },
        {"records": [row(attachment="consent")]},
        assets={
            "consent": {
                "path": "consent.txt",
                "sha256": sha,
                "media_type": "text/plain",
            }
        },
    )
    (src / "consent.txt").write_bytes(blob)
    artifact = publish_dataset(src, tmp_path / "out")
    asset = artifact.root / artifact.manifest["assets"]["consent"]["path"]
    assert asset.read_bytes() == blob
    asset.write_bytes(b"changed")
    with pytest.raises(DatasetError, match="asset_digest_mismatch"):
        load_artifact(artifact.root, artifact.artifact_digest)
    asset.write_bytes(blob)
    with (artifact.root / "data.sqlite").open("ab") as file:
        file.write(b"changed")
    with pytest.raises(DatasetError, match="database_digest_mismatch"):
        load_artifact(artifact.root, artifact.artifact_digest)


def test_missing_asset_and_duplicate_json_fields_fail_publication(tmp_path):
    src = source(
        tmp_path / "source",
        {
            "records": table(
                {"attachment": {"type": "string"}},
                asset_refs=[{"path": "/attachment", "cardinality": "one"}],
            )
        },
        {"records": [row(attachment="missing")]},
    )
    with pytest.raises(DatasetError, match="missing_asset"):
        publish_dataset(src, tmp_path / "out")
    (src / "records.jsonl").write_text(
        '{"record_id":"a","record_id":"b","organization_id":"clinic","attachment":"missing"}\n'
    )
    with pytest.raises(DatasetError, match="duplicate JSON key"):
        publish_dataset(src, tmp_path / "out")


def test_large_jsonl_uses_same_streaming_validation_and_index(tmp_path):
    src = source(
        tmp_path / "source",
        {"events": table({"value": {"type": "string"}})},
        {"events": []},
    )
    with (src / "events.jsonl").open("w") as stream:
        for i in range(12000):
            stream.write(canonical(row(f"{i:06}", value="字" * 256)) + "\n")
    tracemalloc.start()
    try:
        artifact = publish_dataset(src, tmp_path / "out")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert artifact.tables["events"]["row_count"] == 12000
    assert peak < 8 * 1024 * 1024
    with artifact.connect() as db:
        rows = db.execute(
            f"SELECT key FROM table_0 WHERE {sqlite_expression('organization_id')}=? AND key>? ORDER BY key LIMIT 10",
            ("clinic", "011980"),
        ).fetchall()
        assert [item[0] for item in rows] == [f"{i:06}" for i in range(11981, 11991)]


def test_cli_failure_never_claims_success(tmp_path):
    src = source(tmp_path / "source", {"people": table()}, {"people": [row(), row()]})
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "lifeworld.datasets.cli",
            "publish",
            str(src),
            "--output-root",
            str(tmp_path / "out"),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["status"] == "failed"
    assert report["error"]["code"] == "duplicate_key_or_unique"


def test_current_private_policy_datasets_preserve_their_declared_source_rows(tmp_path):
    root = Path(__file__).resolve().parents[1]
    sources = sorted((root / "packages/dataset/source").glob("*/*/dataset.json"))
    assert len(sources) >= 9
    seen = 0
    for source in sources:
        manifest = json.loads(source.read_text())
        artifact = publish_dataset(source, tmp_path / "out")
        for name, table in manifest["tables"].items():
            expected = [
                json.loads(line)
                for line in (source.parent / table["source"]).read_text().splitlines()
                if line
            ]
            with artifact.connect() as db:
                rows = db.execute(
                    f"SELECT data FROM {artifact.tables[name]['sqlite_table']}"
                ).fetchall()
            actual = [json.loads(row[0]) for row in rows]
            assert sorted(map(canonical, actual)) == sorted(map(canonical, expected))
            seen += 1
    assert seen >= 14


def test_timestamp_constant_comparison_uses_actual_instant():
    definition = table(
        {"sent_at": {"type": "string", "format": "date-time"}},
        constraints=[
            {"left": "sent_at", "op": "le", "right_value": "2026-09-07T02:00:00Z"}
        ],
    )
    validate_table(definition)
    validate_record(row(sent_at="2026-09-07T10:00:00+08:00"), definition)
    with pytest.raises(DatasetError, match="business_constraint"):
        validate_record(row(sent_at="2026-09-07T10:00:01+08:00"), definition)


def test_undeclared_foreign_and_index_schema_fields_are_rejected():
    for definition in (
        table(foreign_keys=None),
        table(indexes=[["missing"]]),
        table(
            constraints=[{"left": "record_id", "op": "python", "right_value": "one"}]
        ),
    ):
        with pytest.raises(DatasetError):
            validate_table(definition)


def test_nullable_authority_and_attachment_references_are_real_optional_values(
    tmp_path,
):
    definition = table(
        {
            "person_ref": {"type": ["string", "null"]},
            "report_asset_ref": {"type": ["string", "null"]},
            "related_people": {
                "type": ["array", "null"],
                "items": {"type": ["string", "null"]},
            },
        },
        authority_refs=[
            {"path": "/person_ref", "target_kind": "identity", "cardinality": "one"},
            {
                "path": "/related_people",
                "target_kind": "identity",
                "cardinality": "many",
            },
        ],
        asset_refs=[{"path": "/report_asset_ref", "cardinality": "one"}],
    )
    rows = [
        row("one", person_ref=None, report_asset_ref=None, related_people=None),
        row(
            "two",
            person_ref="patient-1",
            report_asset_ref=None,
            related_people=[None, "patient-2"],
        ),
    ]
    artifact = publish_dataset(
        source(tmp_path / "source", {"records": definition}, {"records": rows}),
        tmp_path / "out",
    )
    assert artifact.tables["records"]["row_count"] == 2
    with pytest.raises(DatasetError, match="invalid_reference"):
        validate_record({**rows[0], "person_ref": ""}, definition)
    with pytest.raises(DatasetError, match="invalid_reference"):
        validate_record({**rows[0], "related_people": [None, "p", "p"]}, definition)


def test_mixed_boolean_number_indexes_are_rejected_instead_of_equal_to_one():
    definition = table({"mixed": {"type": ["boolean", "integer"]}}, indexes=[["mixed"]])
    with pytest.raises(DatasetError, match="ambiguous_index_type"):
        validate_table(definition)


def test_foreign_keys_across_more_than_sqlites_attached_database_limit(tmp_path):
    dependencies = []
    foreign_keys = []
    for number in range(12):
        target = publish_dataset(
            source(
                tmp_path / f"source-{number}",
                {"records": table()},
                {"records": [row()]},
                dataset_id=f"reference-{number}",
            ),
            tmp_path / "published",
        )
        dependencies.append(
            {"ref": target.ref, "artifact_digest": target.artifact_digest}
        )
        foreign_keys.append(
            {
                "fields": ["record_id"],
                "table": "records",
                "target_fields": ["record_id"],
                "dataset_ref": target.ref,
            }
        )
    artifact = publish_dataset(
        source(
            tmp_path / "source",
            {"records": table(foreign_keys=foreign_keys)},
            {"records": [row()]},
            dependencies=dependencies,
        ),
        tmp_path / "published",
    )
    assert artifact.tables["records"]["row_count"] == 1


def test_snapshot_preserves_bytes_without_republishing_and_survives_source_removal(tmp_path, monkeypatch):
    src = source(tmp_path / "input", {"people": table()}, {"people": [row()]})
    published = publish_dataset(src, tmp_path / "public")
    monkeypatch.setattr(artifacts, "_build", lambda *_: pytest.fail("snapshot must not rebuild SQLite"))
    frozen = artifacts.snapshot_artifact(published, tmp_path / "snapshots")
    assert frozen.root != published.root and frozen.lock() == published.lock()
    assert (frozen.root / "data.sqlite").read_bytes() == (published.root / "data.sqlite").read_bytes()
    assert artifacts.snapshot_artifact(published, tmp_path / "snapshots").root == frozen.root
    shutil.rmtree(published.root)
    assert load_artifact(frozen.root, frozen.artifact_digest).lock() == published.lock()
    with frozen.connect() as db:
        assert json.loads(db.execute("SELECT data FROM table_0").fetchone()[0]) == row()
