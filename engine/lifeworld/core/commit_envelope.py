"""Exact, JSON-canonical contract for one committed Kernel transaction.

The envelope is the durable fact shared by the Kernel EventStore, the World
journal, and recovery. Keeping validation here prevents those owners from
silently accepting different transaction shapes.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
import re
from typing import Any, Final


_COMMIT_ID_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")

KERNEL_COMMIT_FIELDS: Final = frozenset(
    {
        "commit_id",
        "commit_seq",
        "events",
        "schedules",
        "effects",
        "revision_updates",
        "receipt",
        "consumed_schedule_ids",
        "world_sec",
    }
)


class KernelCommitContractError(ValueError):
    """A transaction cannot be admitted to the current commit stream."""


def _non_negative_int(value: Any, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise KernelCommitContractError(f"{field_name} must be a non-negative integer")
    return value


def _require_exact_shape(value: dict[str, Any]) -> None:
    commit_id = value["commit_id"]
    if type(commit_id) is not str or _COMMIT_ID_PATTERN.fullmatch(commit_id) is None:
        raise KernelCommitContractError("commit_id must be a closed stable identifier")
    _non_negative_int(value["commit_seq"], "commit_seq")
    _non_negative_int(value["world_sec"], "world_sec")
    for name in ("events", "schedules", "effects"):
        rows = value[name]
        if type(rows) is not list or any(type(row) is not dict for row in rows):
            raise KernelCommitContractError(f"{name} must be an array of objects")
    revisions = value["revision_updates"]
    if type(revisions) is not dict:
        raise KernelCommitContractError("revision_updates must be an object")
    if any(type(owner_ref) is not str for owner_ref in revisions):
        raise KernelCommitContractError("revision_updates keys must be exact strings")
    receipt = value["receipt"]
    if receipt is not None and (
        type(receipt) is not dict
        or set(receipt) != {"key", "value"}
        or type(receipt["key"]) is not str
        or type(receipt["value"]) is not dict
    ):
        raise KernelCommitContractError("receipt containers must use exact types")
    consumed = value["consumed_schedule_ids"]
    if type(consumed) is not list or any(type(item) is not str for item in consumed):
        raise KernelCommitContractError(
            "consumed_schedule_ids must be an array of exact strings"
        )


def _canonical_copy(value: dict[str, Any]) -> dict[str, Any]:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        normalized = json.loads(encoded)
    except (TypeError, ValueError) as error:
        raise KernelCommitContractError(
            "Kernel commit must contain finite JSON values"
        ) from error
    if not isinstance(normalized, dict):
        raise KernelCommitContractError("Kernel commit must be an object")
    return normalized


@dataclass(frozen=True)
class KernelCommitCandidate:
    """Pure, detached candidate; construction mutates no Kernel participant."""

    _envelope: dict[str, Any] = field(repr=False)

    @classmethod
    def from_mapping(
        cls,
        value: dict[str, Any],
        *,
        expected_commit_id: str | None = None,
        expected_commit_seq: int | None = None,
        expected_world_sec: int | None = None,
    ) -> KernelCommitCandidate:
        if type(value) is not dict or set(value) != KERNEL_COMMIT_FIELDS:
            raise KernelCommitContractError("invalid Kernel commit envelope fields")
        _require_exact_shape(value)
        normalized = _canonical_copy(value)
        commit_id = normalized["commit_id"]
        if (
            type(commit_id) is not str
            or _COMMIT_ID_PATTERN.fullmatch(commit_id) is None
        ):
            raise KernelCommitContractError(
                "commit_id must be a closed stable identifier"
            )
        commit_seq = _non_negative_int(normalized["commit_seq"], "commit_seq")
        world_sec = _non_negative_int(normalized["world_sec"], "world_sec")
        if expected_commit_id is not None and commit_id != expected_commit_id:
            raise KernelCommitContractError(
                "Kernel commit_id does not match its transaction owner"
            )
        if expected_commit_seq is not None and commit_seq != expected_commit_seq:
            raise KernelCommitContractError(
                "Kernel commit_seq does not match its EventStore position"
            )
        if expected_world_sec is not None and world_sec != expected_world_sec:
            raise KernelCommitContractError(
                "Kernel commit world_sec does not match its durability record"
            )

        for name in ("events", "schedules", "effects"):
            rows = normalized[name]
            if type(rows) is not list or not all(type(row) is dict for row in rows):
                raise KernelCommitContractError(f"{name} must be an array of objects")
        for event in normalized["events"]:
            if "commit_id" not in event or event["commit_id"] != commit_id:
                raise KernelCommitContractError(
                    "event commit_id does not match its Kernel commit"
                )
            if "commit_seq" not in event or event["commit_seq"] != commit_seq:
                raise KernelCommitContractError(
                    "event commit_seq does not match its Kernel commit"
                )

        revisions = normalized["revision_updates"]
        if type(revisions) is not dict:
            raise KernelCommitContractError("revision_updates must be an object")
        for owner_ref, revision in revisions.items():
            if type(owner_ref) is not str or not owner_ref:
                raise KernelCommitContractError(
                    "revision_updates keys must be non-empty strings"
                )
            _non_negative_int(revision, f"revision_updates.{owner_ref}")

        receipt = normalized["receipt"]
        if receipt is not None and (
            type(receipt) is not dict
            or set(receipt) != {"key", "value"}
            or type(receipt["key"]) is not str
            or not receipt["key"]
            or type(receipt["value"]) is not dict
        ):
            raise KernelCommitContractError("receipt is invalid")
        if receipt is not None:
            receipt_value = receipt["value"]
            if set(receipt_value) != {
                "ok",
                "result",
                "request_id",
                "error_code",
                "changed_refs",
                "kernel_revision",
            }:
                raise KernelCommitContractError("receipt value fields are invalid")
            kernel_revision = receipt_value["kernel_revision"]
            if (
                type(receipt_value["ok"]) is not bool
                or type(receipt_value["result"]) is not dict
                or type(receipt_value["request_id"]) is not str
                or type(receipt_value["error_code"]) is not str
                or type(receipt_value["changed_refs"]) is not list
                or any(
                    type(owner_ref) is not str
                    for owner_ref in receipt_value["changed_refs"]
                )
                or (
                    kernel_revision is not None
                    and (type(kernel_revision) is not int or kernel_revision < 0)
                )
            ):
                raise KernelCommitContractError("receipt value types are invalid")

        consumed = normalized["consumed_schedule_ids"]
        if (
            type(consumed) is not list
            or not all(type(item) is str and item for item in consumed)
            or len(consumed) != len(set(consumed))
        ):
            raise KernelCommitContractError(
                "consumed_schedule_ids must contain unique non-empty strings"
            )
        return cls(normalized)

    @property
    def commit_id(self) -> str:
        value = self._envelope["commit_id"]
        assert type(value) is str
        return value

    @property
    def commit_seq(self) -> int:
        value = self._envelope["commit_seq"]
        assert type(value) is int
        return value

    @property
    def world_sec(self) -> int:
        value = self._envelope["world_sec"]
        assert type(value) is int
        return value

    def as_dict(self) -> dict[str, Any]:
        return deepcopy(self._envelope)
