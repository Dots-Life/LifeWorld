"""Contract for a durable lifecycle cut: new commits and complete owner state.

All time, Actor, delivery and projection state belongs to the same cut. Domain
commit replay alone is insufficient to reconstruct those lifecycle changes.
"""

from __future__ import annotations

from typing import Any

from .commit_envelope import KernelCommitCandidate
from .events import ENGINE_VERSION


WORLD_STATE_CUT_KIND = "world_state_cut"
WORLD_STATE_DELTA_KIND = "world_state_delta"


def validate_state_delta(payload: dict[str, Any], *, world_sec: int) -> None:
    """A delta replaces complete top-level owners, against one exact prefix."""
    if type(payload) is not dict or set(payload) != {
        "after_commit_seq",
        "base_sequence",
        "changes",
        "commits",
    }:
        raise ValueError("invalid World state delta fields")
    for key in ("after_commit_seq", "base_sequence"):
        if type(payload[key]) is not int or payload[key] < -1:
            raise ValueError("invalid World state delta cursor")
    changes = payload["changes"]
    required = {"world_sec", "datetime", "settled_to", "native_clock"}
    if (
        type(changes) is not dict
        or not required <= changes.keys()
        or not changes.keys() <= WORLD_SNAPSHOT_FIELDS | {"development_preview"}
    ):
        raise ValueError("invalid World state delta owners")
    if (
        type(changes["world_sec"]) is not int
        or changes["world_sec"] != world_sec
        or type(changes["settled_to"]) is not int
        or not 0 <= changes["settled_to"] <= world_sec
    ):
        raise ValueError("invalid World state delta time")
    from .native_time import validate_native_clock

    validate_native_clock(changes["native_clock"], world_sec=world_sec)
    commits = payload["commits"]
    if type(commits) is not list:
        raise ValueError("invalid World state delta commits")
    seen = set()
    previous_sec = 0
    for seq, row in enumerate(commits, payload["after_commit_seq"] + 1):
        candidate = KernelCommitCandidate.from_mapping(row, expected_commit_seq=seq)
        if (
            candidate.commit_id in seen
            or not previous_sec <= candidate.world_sec <= changes["settled_to"]
        ):
            raise ValueError("invalid World state delta commit order")
        seen.add(candidate.commit_id)
        previous_sec = candidate.world_sec


def expand_state_delta(payload, previous, *, sequence, world_sec):
    validate_state_delta(payload, world_sec=world_sec)
    if payload["base_sequence"] != sequence - 1:
        raise ValueError("World state delta does not own the preceding durable cut")
    state = {**previous, **payload["changes"]}
    result = {
        "after_commit_seq": payload["after_commit_seq"],
        "state": state,
        "commits": payload["commits"],
    }
    validate_state_cut(result, world_sec=world_sec)
    return result


def validate_state_cut(payload: dict[str, Any], *, world_sec: int) -> None:
    if type(payload) is not dict or set(payload) != {
        "after_commit_seq",
        "state",
        "commits",
    }:
        raise ValueError("invalid World state cut fields")
    after = payload["after_commit_seq"]
    if type(after) is not int or after < -1:
        raise ValueError("invalid World state cut cursor")
    state = payload["state"]
    if type(state) is not dict or set(state) not in (
        WORLD_SNAPSHOT_FIELDS,
        WORLD_SNAPSHOT_FIELDS | {"development_preview"},
    ):
        raise ValueError("invalid World state cut owner fields")
    if (
        state["schema_id"] != "lifeworld.world-snapshot"
        or state["engine_version"] != ENGINE_VERSION
    ):
        raise ValueError("World state cut requires the current World format")
    for key in ("world_sec", "settled_to"):
        if type(state[key]) is not int or state[key] < 0:
            raise ValueError(f"invalid World state cut {key}")
    if state["world_sec"] != world_sec or state["settled_to"] > world_sec:
        raise ValueError("World state cut time differs from durability record")
    kernel = state["kernel"]
    if (
        type(kernel) is not dict
        or set(kernel) != _KERNEL_FIELDS
        or kernel["schema_id"] != "lifeworld.kernel-runtime"
    ):
        raise ValueError("invalid World state cut Kernel metadata")
    from .native_time import validate_native_clock

    native = validate_native_clock(state["native_clock"], world_sec=world_sec)
    if native is not None and native["settled_commit_seq"] > kernel["event_offset"]:
        raise ValueError("native clock references a future World commit")
    commits = payload["commits"]
    if type(commits) is not list or kernel["event_offset"] != after + len(commits):
        raise ValueError("World state cut journal is incomplete")
    seen: set[str] = set()
    previous_sec = 0
    for seq, row in enumerate(commits, after + 1):
        candidate = KernelCommitCandidate.from_mapping(row, expected_commit_seq=seq)
        if candidate.commit_id in seen:
            raise ValueError("duplicate World state cut commit_id")
        if not previous_sec <= candidate.world_sec <= state["settled_to"]:
            raise ValueError("World state cut commit time is invalid")
        seen.add(candidate.commit_id)
        previous_sec = candidate.world_sec


def assemble_state_cut(
    state: dict[str, Any], commits: list[dict[str, Any]]
) -> dict[str, Any]:
    """Join detached owner state and a complete detached authoritative journal."""
    state["kernel"]["event_store"] = {
        "schema_id": "lifeworld.event-store",
        "next_commit_seq": len(commits),
        "commits": commits,
    }
    return state


WORLD_SNAPSHOT_FIELDS = frozenset(
    {
        "schema_id",
        "engine_version",
        "seed",
        "world_sec",
        "datetime",
        "settled_to",
        "handoff_sec",
        "opening_receipt",
        "verification_baseline",
        "assembly_digest",
        "native_clock",
        "rng",
        "event_bus",
        "kernel",
        "systems",
        "apps",
        "renderer_failures",
        "async_queue",
        "actors",
        "documents",
        "personal_devices",
    }
)
_KERNEL_FIELDS = {
    "schema_id",
    "scheduler",
    "unit_of_work",
    "receipts",
    "outbox",
    "projections",
    "causal",
    "event_offset",
}
