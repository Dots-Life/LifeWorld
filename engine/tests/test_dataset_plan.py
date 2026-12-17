"""Real artifact bindings reject incompatible contracts before a World starts."""

from copy import deepcopy
import json

import pytest

from lifeworld.core.events import ENGINE_VERSION
from lifeworld.datasets.artifacts import canonical, publish_dataset
from lifeworld.datasets.plan import (
    _digest,
    normalize_views,
    resolve_data_plan,
    validate_bound_view,
    validate_data_plan,
)
from lifeworld.datasets.schema import DatasetError, validate_field_value


def obj(properties, required=None, extra=False):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": extra,
    }


def make_source(
    data_root,
    dataset_id="sample",
    *,
    payload_schema=None,
    payload="value",
    dependencies=None,
    foreign=False,
):
    root = data_root / dataset_id / "r1"
    root.mkdir(parents=True, exist_ok=True)
    props = {
        "record_id": {"type": "string"},
        "organization_id": {"type": "string"},
        "payload": payload_schema or {"type": "string"},
    }
    definition = {
        "source": "records.jsonl",
        "primary_key": "record_id",
        "schema": obj(props),
        "partition_by": ["organization_id"],
        "authority_refs": [
            {
                "path": "/organization_id",
                "cardinality": "one",
                "target_kind": "organization",
            }
        ],
    }
    if foreign:
        definition["foreign_keys"] = [
            {
                "fields": ["record_id"],
                "table": "records",
                "target_fields": ["record_id"],
                "dataset_ref": "dataset://people@r1",
            }
        ]
    manifest = {
        "schema_id": "lifeworld.dataset",
        "engine_version": ENGINE_VERSION,
        "dataset_id": dataset_id,
        "revision": "r1",
        "tables": {"records": definition},
        "dependencies": dependencies or [],
    }
    (root / "dataset.json").write_text(canonical(manifest) + "\n")
    (root / "records.jsonl").write_text(
        canonical({"record_id": "one", "organization_id": "clinic", "payload": payload})
        + "\n"
    )
    return root


def view(**changes):
    return {
        "dataset_id": "sample",
        "table": "records",
        "where": {"organization_id": "clinic"},
        "fields": "*",
        "writable": True,
        "owner_ref": "clinic",
        **changes,
    }


def owners(**changes):
    return {"organization:clinic": {"records": view(**changes)}}


@pytest.mark.parametrize(
    "available,requested,data,accepted",
    [
        ({"type": "integer"}, {"type": "number"}, 3, True),
        ({"type": "number"}, {"type": "integer"}, 3.5, False),
        ({"type": ["string", "null"]}, {"type": "string"}, None, False),
        ({"type": "string"}, {"type": ["string", "null"]}, "a", True),
        (
            obj({"a": {"type": "integer"}}, extra=True),
            obj({"a": {"type": "integer"}}),
            {"a": 1, "extra": "data"},
            False,
        ),
        (
            obj({}, extra={"type": "string"}),
            obj({}, extra={"type": ["string", "null"]}),
            {"a": "value"},
            True,
        ),
        (
            obj({"a": {"type": "integer"}, "b": {"type": "string"}}),
            obj({"a": {"type": "integer"}}),
            {"a": 1, "b": "extra"},
            False,
        ),
        (
            {"type": "array", "items": {"type": "integer"}},
            {"type": "array", "items": {"type": "number"}},
            [1, 2],
            True,
        ),
        (
            {"type": "boolean", "enum": [True]},
            {"type": "integer", "enum": [1]},
            True,
            False,
        ),
        (
            {"type": "string", "maxLength": 30},
            {"type": "string", "maxLength": 10},
            "short",
            False,
        ),
        (
            obj({"a": {"type": "string"}}, required=[]),
            obj({"a": {"type": "string"}}),
            {},
            False,
        ),
        (
            {"type": "number", "unit": "kg", "enum": [1]},
            {"type": "number", "unit": "lb"},
            1,
            False,
        ),
        (
            {"type": "string", "enum": ["abc"]},
            {"type": "string", "minLength": 3},
            "abc",
            True,
        ),
        (
            {"type": "array", "items": {"type": "integer"}, "minItems": 2},
            {"type": "array", "items": {"type": "integer"}, "minItems": 1},
            [1, 2],
            True,
        ),
    ],
)
def test_projected_consumer_schema_is_proven_against_real_published_table(
    tmp_path, available, requested, data, accepted
):
    artifact = publish_dataset(
        make_source(tmp_path / "data", payload_schema=available, payload=data),
        tmp_path / "published",
    )
    binding = view(fields=["payload"], schema=obj({"payload": requested}))
    normalize_views({"records": binding})
    if not accepted:
        with pytest.raises(DatasetError, match="schema_mismatch"):
            validate_bound_view(binding, artifact, path="test-view")
    else:
        validate_bound_view(binding, artifact, path="test-view")
        with artifact.connect() as db:
            actual = json.loads(db.execute("SELECT data FROM table_0").fetchone()[0])
        validate_field_value({"payload": actual["payload"]}, binding["schema"])


def test_format_scope_partition_and_owner_validation(tmp_path):
    artifact = publish_dataset(
        make_source(
            tmp_path / "data",
            payload_schema={"type": "string", "format": "date"},
            payload="2026-09-07",
        ),
        tmp_path / "out",
    )
    with pytest.raises(DatasetError, match="invalid_format"):
        validate_bound_view(
            view(where={"organization_id": "clinic", "payload": "2026-02-30"}),
            artifact,
            path="view",
        )
    with pytest.raises(DatasetError, match="unbound_partition"):
        validate_bound_view(view(where={}), artifact, path="view")
    with pytest.raises(DatasetError, match="view_owner_scope_mismatch"):
        validate_bound_view(
            view(where={"organization_id": "other"}), artifact, path="view"
        )


def test_independent_data_source_root_cache_and_revision_conflict(
    tmp_path, monkeypatch
):
    src = make_source(tmp_path / "shared-data")
    monkeypatch.setenv("LIFEWORLD_DATASET_SOURCE_ROOT", str(tmp_path / "shared-data"))
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "published"))
    plan = resolve_data_plan(
        [{"ref": "dataset://sample@r1"}],
        owners(),
        [],
        source_root=tmp_path / "private-registry",
    )
    assert validate_data_plan(plan) == plan
    assert not (tmp_path / "private-registry" / "data").exists()
    (src / "records.jsonl").write_text(
        canonical(
            {"record_id": "one", "organization_id": "clinic", "payload": "edited"}
        )
        + "\n"
    )
    with pytest.raises(DatasetError, match="revision_conflict"):
        resolve_data_plan(
            [{"ref": "dataset://sample@r1"}],
            owners(),
            [],
            source_root=tmp_path / "private-registry",
        )


def test_dependency_publication_is_order_independent_and_loaded_lock_is_checked(
    tmp_path, monkeypatch
):
    data_root = tmp_path / "registry" / "data"
    people = publish_dataset(
        make_source(data_root, "people"), tmp_path / "seed-publication"
    )
    make_source(
        data_root,
        "cases",
        dependencies=[{"ref": people.ref, "artifact_digest": people.artifact_digest}],
        foreign=True,
    )
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "published"))
    plan = resolve_data_plan(
        [{"ref": "dataset://cases@r1"}, {"ref": "dataset://people@r1"}],
        {},
        [],
        source_root=tmp_path / "registry",
    )
    assert validate_data_plan(plan) == plan
    broken = deepcopy(plan)
    broken["datasets"] = [
        lock for lock in broken["datasets"] if lock["ref"] == "dataset://cases@r1"
    ]
    broken["content_digest"] = _digest(
        {k: v for k, v in broken.items() if k != "content_digest"}
    )
    with pytest.raises(DatasetError, match="dataset_dependency_mismatch"):
        validate_data_plan(broken)


@pytest.mark.parametrize(
    "change,error",
    [
        ({"dataset_id": "absent"}, "overlay_target_unavailable"),
        ({"table": "absent"}, "overlay_target_unavailable"),
        (
            {
                "data": {
                    "record_id": "different",
                    "organization_id": "clinic",
                    "payload": "new",
                }
            },
            "overlay_key_mismatch",
        ),
        (
            {"data": {"record_id": "new", "organization_id": "clinic", "payload": 123}},
            "type_mismatch",
        ),
    ],
)
def test_resealed_loaded_plan_still_checks_actual_overlay_targets(
    tmp_path, monkeypatch, change, error
):
    make_source(tmp_path / "registry" / "data")
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "published"))
    plan = resolve_data_plan(
        [{"ref": "dataset://sample@r1"}],
        owners(),
        [],
        source_root=tmp_path / "registry",
    )
    plan["overlay"] = [
        {
            "dataset_id": "sample",
            "table": "records",
            "key": "new",
            "operation": "insert",
            "data": {"record_id": "new", "organization_id": "clinic", "payload": "new"},
            **change,
        }
    ]
    plan["content_digest"] = _digest(
        {k: v for k, v in plan.items() if k != "content_digest"}
    )
    with pytest.raises(DatasetError, match=error):
        validate_data_plan(plan)


def test_outer_owner_is_not_a_grant_to_another_organization(tmp_path, monkeypatch):
    make_source(tmp_path / "registry" / "data")
    monkeypatch.setenv("LIFEWORLD_DATASET_ROOT", str(tmp_path / "published"))
    with pytest.raises(DatasetError, match="view_owner_mismatch"):
        resolve_data_plan(
            [{"ref": "dataset://sample@r1"}],
            {"organization:other": {"records": view()}},
            [],
            source_root=tmp_path / "registry",
        )


def test_static_view_filter_requires_same_index_contract_as_runtime(tmp_path):
    artifact = publish_dataset(make_source(tmp_path / "data"), tmp_path / "published")
    with pytest.raises(DatasetError, match="dataset_filter_not_indexed"):
        validate_bound_view(
            view(where={"organization_id": "clinic", "payload": "value"}),
            artifact,
            path="view",
        )
