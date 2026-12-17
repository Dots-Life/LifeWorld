"""Structural isolation for every agent-visible kernel projection."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping


ENGINE_INTERNAL_PROJECTION_KEYS = frozenset(
    {
        "causal_graph",
        "causal_graph_ref",
        "causal_graphs",
        "causal_plan",
        "causal_plans",
        "causal_node_ref",
        "causal_correlation_refs",
        "causal_derivation",
        "driver_observation_refs",
        "external_driver_plan",
        "external_driver_plan_digests",
        "external_driver_plans",
        "parent_causal_node_refs",
        "premise_ref",
        "realized_causal_ledger",
        "root_causal_node_refs",
        "scenario_premise",
        "scenario_premise_ref",
    }
)

_CAUSAL_CONTAINER_MARKERS = frozenset(
    {
        "causal_graph_ref",
        "causal_node_ref",
        "causal_correlation_refs",
        "causal_derivation",
        "driver_observation_refs",
        "parent_causal_node_refs",
        "root_causal_node_refs",
    }
)


def strip_engine_internal_projection(value: Any) -> Any:
    """Deep-copy while removing engine-only causal authoring and provenance.

    source_ref is a legitimate field for ordinary information and policy
    products. It is removed only from an object that also carries a causal
    envelope marker.
    """

    if isinstance(value, Mapping):
        keys = set(value)
        causal_container = bool(keys & _CAUSAL_CONTAINER_MARKERS)
        return {
            key: strip_engine_internal_projection(item)
            for key, item in value.items()
            if key not in ENGINE_INTERNAL_PROJECTION_KEYS
            and not (causal_container and key == "source_ref")
        }
    if isinstance(value, list):
        return [strip_engine_internal_projection(item) for item in value]
    if isinstance(value, tuple):
        return tuple(strip_engine_internal_projection(item) for item in value)
    return deepcopy(value)


def projection_path_is_engine_internal(path: str) -> bool:
    """Return whether an event or payload path uses hidden internals."""

    return any(part in ENGINE_INTERNAL_PROJECTION_KEYS for part in str(path).split("."))


def contains_engine_internal_projection_key(value: Any) -> bool:
    """Detect hidden engine fields at arbitrary nesting for fail-closed inputs."""

    if isinstance(value, Mapping):
        return any(
            key in ENGINE_INTERNAL_PROJECTION_KEYS
            or contains_engine_internal_projection_key(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_engine_internal_projection_key(item) for item in value)
    return False
