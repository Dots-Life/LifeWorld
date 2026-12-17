"""The engine-side typed verifier projection over registered World truths.

The catalog itself lives in :mod:`lifeworld.verifier.truth_catalog`, which
Harbor mirrors. This module holds what only the engine can do: bind catalog
entries to the C-02 business registry and project them into typed values with
provenance and an evidence cut. It never exposes snapshots, stores, arbitrary
rows, or agent-visible data.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..core.business_truth import BusinessTruthError, BusinessTruthRegistry
from .truth_catalog import (
    VerifierTruthCatalog,
    VerifierTruthContractError,
    current_verifier_truth_catalog,
)


TYPED_TRUTH_PROJECTION_SCHEMA_ID = "lifeworld.typed-truth-projection"


def _canonical_string(value: Any, *, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise VerifierTruthContractError(f"{label} must be a canonical string")
    return value


def validate_business_bindings(
    catalog: VerifierTruthCatalog, registry: BusinessTruthRegistry
) -> None:
    """Check every business-projection entry against the live C-02 registry.

    The catalog names an owner, a query, a result path, and a lifecycle state.
    None of that is trustworthy on its own -- a record type may be renamed or a
    state retired -- so the binding is re-proved against C-02 on every
    projection rather than assumed at authoring time.
    """

    if not isinstance(catalog, VerifierTruthCatalog):
        raise TypeError("catalog must be VerifierTruthCatalog")
    if not isinstance(registry, BusinessTruthRegistry):
        raise TypeError("registry must be BusinessTruthRegistry")
    for definition in catalog.truths:
        source = definition.source
        if source["kind"] != "business_projection":
            continue
        try:
            record = registry.require(source["record_type"])
            owner_ref = registry.owner_ref(source["record_type"])
        except BusinessTruthError as exc:
            raise VerifierTruthContractError(str(exc)) from exc
        if owner_ref != definition.owner_ref:
            raise VerifierTruthContractError(
                f"{definition.truth_ref}: catalog owner does not match C-02"
            )
        projection = next(
            (row for row in record.projections if row.query == source["query"]),
            None,
        )
        if projection is None or projection.result_path != source["result_path"]:
            raise VerifierTruthContractError(
                f"{definition.truth_ref}: catalog query is not a C-02 projection"
            )
        predicate = source["predicate"]
        if predicate is None:
            continue
        try:
            field = record.field_contract(predicate["field"])
        except BusinessTruthError as exc:
            raise VerifierTruthContractError(str(exc)) from exc
        if (
            field.contract_id != "scalar.state"
            or predicate["equals"] not in record.lifecycle.states
        ):
            raise VerifierTruthContractError(
                f"{definition.truth_ref}: predicate is not a registered lifecycle state"
            )


def _projection_rows(result: dict[str, Any], result_path: str) -> list[dict[str, Any]]:
    if result_path == "$":
        return [result]
    if not result_path.endswith("[]"):
        raise VerifierTruthContractError("only record-list projections are registered")
    root = result_path.removesuffix("[]")
    if (
        type(result) is not dict
        or set(result) != {root}
        or type(result[root]) is not list
    ):
        raise VerifierTruthContractError("owner projection result has an invalid shape")
    if any(type(row) is not dict for row in result[root]):
        raise VerifierTruthContractError("owner projection rows must be exact objects")
    return result[root]


def _canonical_digest(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _reduce(reducer: str, matched: list[dict[str, Any]], predicate: Any) -> Any:
    """Collapse the matched owner rows into the reducer's single typed value.

    Numeric reducers read the field the predicate names, so the catalog -- not
    this code -- decides which column a minimum or a sum is taken over.

    ``minimum``/``maximum`` over no rows return None: "the earliest booking"
    is genuinely absent before anything is booked, and that is a fact about the
    world rather than a contract violation. Scoring treats a missing required
    truth as a fault, so the absence still cannot be silently read as success.
    """
    if reducer == "count":
        return len(matched)
    if reducer == "any":
        return bool(matched)
    if reducer == "none":
        return not matched
    value_field = predicate["value_field"]
    values: list[float] = []
    for row in matched:
        raw = row.get(value_field)
        if type(raw) is bool or type(raw) not in {int, float}:
            raise VerifierTruthContractError(
                f"reducer {reducer!r} needs numeric {value_field!r}"
            )
        values.append(float(raw))
    if reducer == "sum":
        return sum(values)
    if not values:
        return None
    return min(values) if reducer == "minimum" else max(values)


def project_world_truths(
    world: Any,
    *,
    actor_ref: str,
    task_id: str,
    truth_refs: tuple[str, ...],
) -> dict[str, Any]:
    """Build only the compiled Task's registered World truth projection."""

    _canonical_string(actor_ref, label="actor_ref")
    _canonical_string(task_id, label="task_id")
    if type(truth_refs) is not tuple or any(type(row) is not str for row in truth_refs):
        raise VerifierTruthContractError("truth_refs must be an exact string tuple")
    registry = getattr(world, "business_truth", None)
    kernel = getattr(world, "kernel", None)
    if not isinstance(registry, BusinessTruthRegistry) or kernel is None:
        raise VerifierTruthContractError("World has no C-02 truth runtime")
    catalog = current_verifier_truth_catalog()
    validate_business_bindings(catalog, registry)
    catalog_order = tuple(row.truth_ref for row in catalog.truths)
    if truth_refs != tuple(row for row in catalog_order if row in set(truth_refs)):
        raise VerifierTruthContractError(
            "truth_refs must be unique and follow canonical catalog order"
        )
    definitions = tuple(catalog.require_truth(row) for row in truth_refs)
    event_store_position = getattr(
        getattr(kernel, "event_store", None), "position", None
    )
    world_sec = getattr(getattr(world, "clock", None), "seconds", lambda: None)()
    if type(event_store_position) is not int or type(world_sec) is not int:
        raise VerifierTruthContractError("World has no stable evidence high-water cut")
    cut = {
        "event_store_position": event_store_position,
        "world_sec": world_sec,
    }
    projected: list[dict[str, Any]] = []
    for definition in definitions:
        source = definition.source
        if source["kind"] != "business_projection":
            continue
        result = kernel.query_truth(source["query"], {}, actor_ref)
        rows = _projection_rows(result, source["result_path"])
        if rows:
            registry.validate_projection_sample(
                source["record_type"], source["query"], result
            )
        record = registry.require(source["record_type"])
        predicate = source["predicate"]
        if predicate is None:
            matched = list(rows)
        else:
            matched = [
                row for row in rows if row[predicate["field"]] == predicate["equals"]
            ]
        record_ids = sorted(row[record.id_field] for row in matched)
        value = _reduce(source["reducer"], matched, predicate)
        value_digest = _canonical_digest(
            {
                "truth_ref": definition.truth_ref,
                "value": value,
                "record_ids": record_ids,
                "cut": cut,
            }
        )
        projected.append(
            {
                "truth_ref": definition.truth_ref,
                "owner_ref": definition.owner_ref,
                "value_schema": definition.value_schema,
                "value": value,
                "provenance": {
                    "kind": "owner_projection",
                    "record_type": source["record_type"],
                    "query": source["query"],
                    "record_ids": record_ids,
                    "cut": cut,
                    "value_digest": value_digest,
                    "taint": ["world"],
                },
            }
        )
    return {
        "schema_id": TYPED_TRUTH_PROJECTION_SCHEMA_ID,
        "task_id": task_id,
        "truths": projected,
    }
