"""Typed causal provenance for external authoring and realized dynamics.

Committed Event.event_id values identify journal occurrences. Stable causal node
references identify authored observations or deterministic process outputs; the
identities are intentionally independent.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Protocol

from .clock import parse_world_datetime
from .producers import producer_system_for_source

if TYPE_CHECKING:
    from .events import Event


CAUSAL_GRAPH_SCHEMA_ID = "lifeworld.causal-event-graph"
CAUSAL_ENVELOPE_FIELDS = (
    "causal_graph_ref",
    "causal_node_ref",
    "root_causal_node_refs",
    "parent_causal_node_refs",
    "causal_correlation_refs",
    "source_ref",
)
CAUSAL_ENVELOPE_ARRAY_FIELDS = frozenset(
    {
        "root_causal_node_refs",
        "parent_causal_node_refs",
        "causal_correlation_refs",
    }
)

_QUALIFIED_REF = re.compile(r"^[a-z][a-z0-9_-]*(?::[A-Za-z0-9][A-Za-z0-9._-]*)+$")
_REF_PREFIXES = {
    "causal_graph_ref": "causal-graph:",
    "graph_ref": "causal-graph:",
    "causal_node_ref": "causal-node:",
    "root_causal_node_ref": "causal-node:",
    "parent_causal_node_ref": "causal-node:",
    "causal_correlation_ref": "causal-correlation:",
    "producer_process_ref": "process:",
    "source_ref": "source:",
}
_SOURCE_KINDS = frozenset(
    {
        "environment",
        "institution",
        "model",
        "operations",
        "public_authority",
        "supply_network",
        "world_data",
    }
)
_AUTHORED_SOURCE_KINDS = _SOURCE_KINDS - {"model", "supply_network"}
_ORIGIN_KINDS = frozenset({"authored_exogenous", "realized_process"})
_FORBIDDEN_AUTHORING_KEYS = frozenset(
    {
        "after_agent",
        "agent_action",
        "agent_command",
        "agent_condition",
        "agent_observation",
        "expected_agent_action",
        "if_agent",
        "tool_call",
        "verifier",
        "when_agent",
    }
)


class CausalContractError(ValueError):
    """An external causal graph, envelope, or realized link is malformed."""


class CausalEventContractRegistry(Protocol):
    """Narrow dependency on the canonical EventContract classification."""

    def is_external_driver_only(self, event_type: str) -> bool: ...


def _closed_object(
    value: Any,
    *,
    required: Iterable[str],
    allowed: Iterable[str],
    context: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise CausalContractError(f"{context} must be an object")
    if any(not isinstance(key, str) for key in value):
        raise CausalContractError(f"{context} field names must be strings")
    required_fields = frozenset(required)
    allowed_fields = frozenset(allowed)
    missing = sorted(required_fields - set(value))
    if missing:
        raise CausalContractError(
            f"{context} missing required fields: {', '.join(missing)}"
        )
    unknown = sorted(set(value) - allowed_fields)
    if unknown:
        raise CausalContractError(f"{context} has unknown fields: {', '.join(unknown)}")
    return value


def _qualified_ref(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not _QUALIFIED_REF.fullmatch(value):
        raise CausalContractError(
            f"{field_name} must be a qualified reference such as namespace:value"
        )
    if len(value) > 256:
        raise CausalContractError(f"{field_name} must not exceed 256 characters")
    required_prefix = _REF_PREFIXES.get(field_name)
    if required_prefix is not None and not value.startswith(required_prefix):
        namespace = required_prefix.removesuffix(":")
        raise CausalContractError(f"{field_name} must use the {namespace} namespace")
    return value


def _qualified_ref_array(
    value: Any,
    *,
    field_name: str,
    item_field_name: str,
) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise CausalContractError(f"{field_name} must be a non-empty array")
    refs = tuple(_qualified_ref(item, field_name=item_field_name) for item in value)
    if refs != tuple(sorted(set(refs))):
        raise CausalContractError(
            f"{field_name} must contain unique references in canonical order"
        )
    return refs


def _exact_system_identifier(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", value):
        raise CausalContractError(f"{field_name} must be an exact system identifier")
    return value


def _whole_second_instant(value: Any, *, field_name: str) -> datetime:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CausalContractError(f"{field_name} must be an exact ISO-8601 timestamp")
    try:
        instant = parse_world_datetime(value, label=field_name)
    except ValueError as exc:
        raise CausalContractError(str(exc)) from exc
    if instant.microsecond:
        raise CausalContractError(f"{field_name} must resolve to a whole second")
    return instant


def reject_agent_conditioning(value: Any, *, path: str = "causal_graph") -> None:
    """Reject benchmark/evaluator-conditioned authoring at any nesting depth."""
    if isinstance(value, Mapping):
        for field_name, item in value.items():
            if not isinstance(field_name, str):
                raise CausalContractError(
                    f"{path}: causal authoring field names must be strings"
                )
            if field_name.lower() in _FORBIDDEN_AUTHORING_KEYS:
                raise CausalContractError(
                    f"{path}.{field_name}: Agent-conditioned causal events are forbidden"
                )
            reject_agent_conditioning(item, path=f"{path}.{field_name}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            reject_agent_conditioning(item, path=f"{path}[{index}]")


@dataclass(frozen=True)
class CausalEnvelope:
    """Stable authored/realized provenance carried by a causal event."""

    causal_graph_ref: str
    causal_node_ref: str
    root_causal_node_refs: tuple[str, ...]
    parent_causal_node_refs: tuple[str, ...]
    causal_correlation_refs: tuple[str, ...]
    source_ref: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CausalEnvelope":
        row = _closed_object(
            value,
            required=CAUSAL_ENVELOPE_FIELDS,
            allowed=CAUSAL_ENVELOPE_FIELDS,
            context="causal envelope",
        )
        return cls(
            causal_graph_ref=_qualified_ref(
                row["causal_graph_ref"], field_name="causal_graph_ref"
            ),
            causal_node_ref=_qualified_ref(
                row["causal_node_ref"], field_name="causal_node_ref"
            ),
            root_causal_node_refs=_qualified_ref_array(
                row["root_causal_node_refs"],
                field_name="root_causal_node_refs",
                item_field_name="root_causal_node_ref",
            ),
            parent_causal_node_refs=_qualified_ref_array(
                row["parent_causal_node_refs"],
                field_name="parent_causal_node_refs",
                item_field_name="parent_causal_node_ref",
            ),
            causal_correlation_refs=_qualified_ref_array(
                row["causal_correlation_refs"],
                field_name="causal_correlation_refs",
                item_field_name="causal_correlation_ref",
            ),
            source_ref=_qualified_ref(row["source_ref"], field_name="source_ref"),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "causal_graph_ref": self.causal_graph_ref,
            "causal_node_ref": self.causal_node_ref,
            "root_causal_node_refs": list(self.root_causal_node_refs),
            "parent_causal_node_refs": list(self.parent_causal_node_refs),
            "causal_correlation_refs": list(self.causal_correlation_refs),
            "source_ref": self.source_ref,
        }

    def as_event_fields(self) -> dict[str, Any]:
        return {
            "causal_graph_ref": self.causal_graph_ref,
            "causal_node_ref": self.causal_node_ref,
            "root_causal_node_refs": self.root_causal_node_refs,
            "parent_causal_node_refs": self.parent_causal_node_refs,
            "causal_correlation_refs": self.causal_correlation_refs,
            "source_ref": self.source_ref,
        }


def causal_envelope_from_payload(
    payload: Mapping[str, Any],
) -> CausalEnvelope | None:
    """Return a complete envelope and reject partial declarations.

    source_ref can occur in non-causal domain payloads. A payload declares
    causal provenance by using any of the other five envelope fields.
    """
    declaration_fields = CAUSAL_ENVELOPE_FIELDS[:-1]
    if not any(field_name in payload for field_name in declaration_fields):
        return None
    missing = [
        field_name for field_name in CAUSAL_ENVELOPE_FIELDS if field_name not in payload
    ]
    if missing:
        raise CausalContractError(
            "causal envelope missing required fields: " + ", ".join(missing)
        )
    return CausalEnvelope.from_mapping(
        {field_name: payload[field_name] for field_name in CAUSAL_ENVELOPE_FIELDS}
    )


@dataclass(frozen=True)
class CausalSource:
    source_ref: str
    kind: str
    producer_system: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CausalSource":
        row = _closed_object(
            value,
            required=("source_ref", "kind", "producer_system"),
            allowed=("source_ref", "kind", "producer_system"),
            context="causal source",
        )
        source_ref = _qualified_ref(row["source_ref"], field_name="source_ref")
        kind = row["kind"]
        if not isinstance(kind, str) or kind not in _SOURCE_KINDS:
            raise CausalContractError(
                f"causal source kind must be one of {sorted(_SOURCE_KINDS)}"
            )
        producer_system = _exact_system_identifier(
            row["producer_system"], field_name="causal source producer_system"
        )
        return cls(source_ref, kind, producer_system)

    def as_dict(self) -> dict[str, str]:
        return {
            "source_ref": self.source_ref,
            "kind": self.kind,
            "producer_system": self.producer_system,
        }


@dataclass(frozen=True)
class DelayRange:
    minimum_sec: int
    maximum_sec: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "DelayRange":
        row = _closed_object(
            value,
            required=("minimum_sec", "maximum_sec"),
            allowed=("minimum_sec", "maximum_sec"),
            context="delay range",
        )
        minimum = row["minimum_sec"]
        maximum = row["maximum_sec"]
        if (
            isinstance(minimum, bool)
            or not isinstance(minimum, int)
            or isinstance(maximum, bool)
            or not isinstance(maximum, int)
        ):
            raise CausalContractError("delay range bounds must be integers")
        if minimum < 0 or maximum < minimum:
            raise CausalContractError(
                "delay range must satisfy 0 <= minimum_sec <= maximum_sec"
            )
        return cls(minimum, maximum)

    def as_dict(self) -> dict[str, int]:
        return {
            "minimum_sec": self.minimum_sec,
            "maximum_sec": self.maximum_sec,
        }


@dataclass(frozen=True)
class CausalNode:
    envelope: CausalEnvelope
    event_type: str
    payload: dict[str, Any]
    delay: DelayRange

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CausalNode":
        fields = (*CAUSAL_ENVELOPE_FIELDS, "event_type", "payload", "delay")
        row = _closed_object(
            value,
            required=fields,
            allowed=fields,
            context="causal node",
        )
        event_type = row["event_type"]
        if (
            not isinstance(event_type, str)
            or not event_type
            or event_type != event_type.strip()
        ):
            raise CausalContractError(
                "causal node event_type must be an exact non-empty string"
            )
        payload = row["payload"]
        if not isinstance(payload, dict):
            raise CausalContractError("causal node payload must be an object")
        duplicated = sorted(set(payload) & set(CAUSAL_ENVELOPE_FIELDS))
        if duplicated:
            raise CausalContractError(
                "causal node payload duplicates envelope fields: "
                + ", ".join(duplicated)
            )
        reject_agent_conditioning(payload, path="causal node payload")
        envelope = CausalEnvelope.from_mapping(
            {field_name: row[field_name] for field_name in CAUSAL_ENVELOPE_FIELDS}
        )
        return cls(
            envelope,
            event_type,
            dict(payload),
            DelayRange.from_mapping(row["delay"]),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.envelope.as_dict(),
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "delay": self.delay.as_dict(),
        }


@dataclass(frozen=True)
class CausalGraph:
    """A topologically ordered forest of independently correlated components."""

    graph_ref: str
    starts_at: datetime
    horizon_sec: int
    sources: tuple[CausalSource, ...]
    nodes: tuple[CausalNode, ...]

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any],
        *,
        event_contracts: CausalEventContractRegistry,
    ) -> "CausalGraph":
        row = _closed_object(
            value,
            required=(
                "schema_id",
                "graph_ref",
                "starts_at",
                "horizon_sec",
                "sources",
                "nodes",
            ),
            allowed=(
                "schema_id",
                "graph_ref",
                "starts_at",
                "horizon_sec",
                "sources",
                "nodes",
            ),
            context="causal graph",
        )
        if row["schema_id"] != CAUSAL_GRAPH_SCHEMA_ID:
            raise CausalContractError(
                f"causal graph schema_id must be {CAUSAL_GRAPH_SCHEMA_ID}"
            )
        reject_agent_conditioning(row)
        graph_ref = _qualified_ref(row["graph_ref"], field_name="graph_ref")
        starts_at = _whole_second_instant(row["starts_at"], field_name="starts_at")
        horizon_sec = row["horizon_sec"]
        if (
            isinstance(horizon_sec, bool)
            or not isinstance(horizon_sec, int)
            or horizon_sec <= 0
        ):
            raise CausalContractError(
                "causal graph horizon_sec must be a positive integer"
            )
        if not isinstance(row["sources"], list) or not row["sources"]:
            raise CausalContractError("causal graph sources must be a non-empty array")
        sources = tuple(CausalSource.from_mapping(item) for item in row["sources"])
        invalid_source_kinds = sorted(
            {
                source.kind
                for source in sources
                if source.kind not in _AUTHORED_SOURCE_KINDS
            }
        )
        if invalid_source_kinds:
            raise CausalContractError(
                "external-driver graph sources must be observations or "
                "publications; invalid kinds: " + ", ".join(invalid_source_kinds)
            )
        if any(source.producer_system != "external-driver" for source in sources):
            raise CausalContractError(
                "external-driver graph sources must be owned by external-driver"
            )
        source_refs = [source.source_ref for source in sources]
        if len(source_refs) != len(set(source_refs)):
            raise CausalContractError("causal graph source_ref values must be unique")
        if not isinstance(row["nodes"], list) or not row["nodes"]:
            raise CausalContractError("causal graph nodes must be a non-empty array")
        nodes = tuple(CausalNode.from_mapping(item) for item in row["nodes"])
        graph = cls(graph_ref, starts_at, horizon_sec, sources, nodes)
        graph._validate(event_contracts=event_contracts)
        return graph

    def _validate(
        self,
        *,
        event_contracts: CausalEventContractRegistry,
    ) -> None:
        source_refs = {source.source_ref for source in self.sources}
        by_ref: dict[str, CausalNode] = {}
        roots: dict[str, CausalNode] = {}
        correlation_roots: dict[str, str] = {}
        latest_offsets: dict[str, int] = {}

        for node in self.nodes:
            envelope = node.envelope
            node_ref = envelope.causal_node_ref
            if node_ref in by_ref:
                raise CausalContractError(f"duplicate causal_node_ref: {node_ref}")
            if envelope.causal_graph_ref != self.graph_ref:
                raise CausalContractError(
                    f"{node_ref}: causal_graph_ref does not resolve to its graph"
                )
            if envelope.source_ref not in source_refs:
                raise CausalContractError(
                    f"{node_ref}: unknown source_ref {envelope.source_ref}"
                )
            try:
                external_driver_only = event_contracts.is_external_driver_only(
                    node.event_type
                )
            except (TypeError, ValueError) as exc:
                raise CausalContractError(
                    f"{node_ref}: unknown event_type {node.event_type!r}"
                ) from exc
            if not external_driver_only:
                raise CausalContractError(
                    f"{node_ref}: event_type is not classified external-driver-only"
                )

            is_root = envelope.root_causal_node_refs == (
                node_ref,
            ) and envelope.parent_causal_node_refs == (node_ref,)
            declares_self = (
                node_ref in envelope.root_causal_node_refs
                or node_ref in envelope.parent_causal_node_refs
            )
            if is_root:
                if len(envelope.causal_correlation_refs) != 1:
                    raise CausalContractError(
                        f"{node_ref}: authored root must declare one causal correlation"
                    )
                correlation_ref = envelope.causal_correlation_refs[0]
                existing_root = correlation_roots.get(correlation_ref)
                if existing_root is not None:
                    raise CausalContractError(
                        f"{node_ref}: causal correlation is already owned by "
                        f"root {existing_root}"
                    )
                roots[node_ref] = node
                correlation_roots[correlation_ref] = node_ref
                latest_offsets[node_ref] = node.delay.maximum_sec
            else:
                if declares_self:
                    raise CausalContractError(
                        f"{node_ref}: authored root must self-reference root and parent"
                    )
                if (
                    len(envelope.root_causal_node_refs) != 1
                    or len(envelope.parent_causal_node_refs) != 1
                    or len(envelope.causal_correlation_refs) != 1
                ):
                    raise CausalContractError(
                        f"{node_ref}: authored forest child must declare one root, "
                        "parent, and causal correlation"
                    )
                parent_ref = envelope.parent_causal_node_refs[0]
                parent = by_ref.get(parent_ref)
                if parent is None:
                    raise CausalContractError(
                        f"{node_ref}: parent causal node must be declared earlier"
                    )
                if node.delay.minimum_sec < 1:
                    raise CausalContractError(
                        f"{node_ref}: child delay minimum_sec must be positive"
                    )
                if (
                    envelope.root_causal_node_refs
                    != parent.envelope.root_causal_node_refs
                ):
                    raise CausalContractError(
                        f"{node_ref}: root causal node does not match its parent component"
                    )
                if (
                    envelope.causal_correlation_refs
                    != parent.envelope.causal_correlation_refs
                ):
                    raise CausalContractError(
                        f"{node_ref}: causal correlation does not match its parent component"
                    )
                latest_offsets[node_ref] = (
                    latest_offsets[parent_ref] + node.delay.maximum_sec
                )

            if latest_offsets[node_ref] > self.horizon_sec:
                raise CausalContractError(
                    f"{node_ref}: maximum causal path exceeds horizon_sec"
                )
            by_ref[node_ref] = node

        if not roots:
            raise CausalContractError(
                "causal graph must contain at least one self-referencing root"
            )

    @property
    def root_nodes(self) -> tuple[CausalNode, ...]:
        return tuple(
            node
            for node in self.nodes
            if node.envelope.root_causal_node_refs == (node.envelope.causal_node_ref,)
            and node.envelope.parent_causal_node_refs
            == (node.envelope.causal_node_ref,)
        )

    @property
    def causal_correlation_refs(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                correlation_ref
                for node in self.root_nodes
                for correlation_ref in node.envelope.causal_correlation_refs
            )
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_id": CAUSAL_GRAPH_SCHEMA_ID,
            "graph_ref": self.graph_ref,
            "starts_at": self.starts_at.isoformat(),
            "horizon_sec": self.horizon_sec,
            "sources": [source.as_dict() for source in self.sources],
            "nodes": [node.as_dict() for node in self.nodes],
        }


class ExternalDriverPlanRegistry:
    """Engine-owned registry of compiled external-driver nodes and source owners."""

    def __init__(self) -> None:
        self._graphs: dict[str, CausalGraph] = {}
        self._correlations: set[str] = set()
        self._nodes: dict[str, tuple[CausalGraph, CausalNode]] = {}

    def register(self, graph: CausalGraph) -> None:
        self.register_many((graph,))

    def register_many(self, graphs: Iterable[CausalGraph]) -> None:
        """Atomically validate then register a compiled plan batch."""
        values = tuple(graphs)
        if not values or any(not isinstance(graph, CausalGraph) for graph in values):
            raise CausalContractError(
                "external driver registry requires a non-empty CausalGraph batch"
            )
        graph_refs = tuple(graph.graph_ref for graph in values)
        if len(graph_refs) != len(set(graph_refs)):
            raise CausalContractError("duplicate graph_ref in compiled plan batch")
        duplicate_graphs = sorted(set(graph_refs) & set(self._graphs))
        if duplicate_graphs:
            raise CausalContractError(
                "duplicate graph_ref: " + ", ".join(duplicate_graphs)
            )
        correlations = tuple(
            correlation
            for graph in values
            for correlation in graph.causal_correlation_refs
        )
        if len(correlations) != len(set(correlations)):
            raise CausalContractError(
                "duplicate causal_correlation_refs in compiled plan batch"
            )
        duplicate_correlations = sorted(set(correlations) & self._correlations)
        if duplicate_correlations:
            raise CausalContractError(
                "duplicate causal_correlation_refs: "
                + ", ".join(duplicate_correlations)
            )
        node_rows = tuple(
            (node.envelope.causal_node_ref, graph, node)
            for graph in values
            for node in graph.nodes
        )
        node_refs = tuple(node_ref for node_ref, _, _ in node_rows)
        if len(node_refs) != len(set(node_refs)):
            raise CausalContractError(
                "duplicate causal_node_ref values in compiled plan batch"
            )
        duplicate_nodes = sorted(set(node_refs) & set(self._nodes))
        if duplicate_nodes:
            raise CausalContractError(
                "duplicate causal_node_ref values: " + ", ".join(duplicate_nodes)
            )
        self._graphs.update({graph.graph_ref: graph for graph in values})
        self._correlations.update(correlations)
        self._nodes.update(
            {node_ref: (graph, node) for node_ref, graph, node in node_rows}
        )

    def graphs(self) -> tuple[CausalGraph, ...]:
        return tuple(self._graphs[graph_ref] for graph_ref in sorted(self._graphs))

    def require(self, graph_ref: str) -> CausalGraph:
        try:
            return self._graphs[graph_ref]
        except KeyError as exc:
            raise CausalContractError(f"unknown causal graph: {graph_ref}") from exc

    def node_or_none(self, graph_ref: str, node_ref: str) -> CausalNode | None:
        row = self._nodes.get(node_ref)
        if row is None or row[0].graph_ref != graph_ref:
            return None
        return row[1]

    def require_source(self, graph_ref: str, source_ref: str) -> CausalSource:
        graph = self.require(graph_ref)
        source = next(
            (item for item in graph.sources if item.source_ref == source_ref),
            None,
        )
        if source is None:
            raise CausalContractError(f"{graph_ref}: unknown source_ref {source_ref}")
        return source

    def resolve_authored_envelope(self, envelope: CausalEnvelope) -> CausalNode:
        """Resolve an external authored node exactly."""
        node = self.node_or_none(envelope.causal_graph_ref, envelope.causal_node_ref)
        if node is None:
            raise CausalContractError(
                f"unknown authored causal node in "
                f"{envelope.causal_graph_ref}: {envelope.causal_node_ref}"
            )
        if node.envelope != envelope:
            raise CausalContractError(
                f"{envelope.causal_node_ref}: committed authored envelope "
                "does not match registry"
            )
        self.require_source(envelope.causal_graph_ref, envelope.source_ref)
        return node


@dataclass(frozen=True)
class CausalDerivation:
    """Closed replay identity for one realized process output."""

    producer_process_ref: str
    tick: int
    input_refs: tuple[str, ...]
    event_type: str
    output_discriminator: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CausalDerivation":
        row = _closed_object(
            value,
            required=(
                "producer_process_ref",
                "tick",
                "input_refs",
                "event_type",
                "output_discriminator",
            ),
            allowed=(
                "producer_process_ref",
                "tick",
                "input_refs",
                "event_type",
                "output_discriminator",
            ),
            context="causal derivation",
        )
        producer_process_ref = _qualified_ref(
            row["producer_process_ref"],
            field_name="producer_process_ref",
        )
        tick = row["tick"]
        if isinstance(tick, bool) or not isinstance(tick, int) or tick < 0:
            raise CausalContractError(
                "causal derivation tick must be a non-negative integer"
            )
        input_refs = _qualified_ref_array(
            row["input_refs"],
            field_name="causal derivation input_refs",
            item_field_name="input_ref",
        )
        event_type = row["event_type"]
        if not isinstance(event_type, str) or not re.fullmatch(
            r"[A-Z][A-Za-z0-9]*", event_type
        ):
            raise CausalContractError(
                "causal derivation event_type must be an exact event identifier"
            )
        output_discriminator = row["output_discriminator"]
        if not isinstance(output_discriminator, str) or not re.fullmatch(
            r"[a-z][a-z0-9._-]*", output_discriminator
        ):
            raise CausalContractError(
                "causal derivation output_discriminator must be an exact identifier"
            )
        return cls(
            producer_process_ref,
            tick,
            input_refs,
            event_type,
            output_discriminator,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "producer_process_ref": self.producer_process_ref,
            "tick": self.tick,
            "input_refs": list(self.input_refs),
            "event_type": self.event_type,
            "output_discriminator": self.output_discriminator,
        }


def causal_derivation_from_payload(
    payload: Mapping[str, Any],
) -> CausalDerivation | None:
    """Return the persisted closed derivation descriptor, when declared."""
    if "causal_derivation" not in payload:
        return None
    value = payload["causal_derivation"]
    if not isinstance(value, Mapping):
        raise CausalContractError("causal_derivation must be an object")
    return CausalDerivation.from_mapping(value)


@dataclass(frozen=True)
class DerivedCausalSource:
    """Engine-owned authority for one realized process source."""

    source_ref: str
    producer_system: str
    producer_process_ref: str
    event_types: tuple[str, ...]

    @classmethod
    def create(
        cls,
        *,
        source_ref: str,
        producer_system: str,
        producer_process_ref: str,
        event_types: Iterable[str],
    ) -> "DerivedCausalSource":
        source_ref = _qualified_ref(source_ref, field_name="source_ref")
        producer_system = _exact_system_identifier(
            producer_system, field_name="derived source producer_system"
        )
        producer_process_ref = _qualified_ref(
            producer_process_ref,
            field_name="producer_process_ref",
        )
        if isinstance(event_types, str):
            raise CausalContractError("derived source event_types must be an array")
        values = tuple(event_types)
        if (
            not values
            or values != tuple(sorted(set(values)))
            or any(
                not isinstance(item, str)
                or not re.fullmatch(r"[A-Z][A-Za-z0-9]*", item)
                for item in values
            )
        ):
            raise CausalContractError(
                "derived source event_types must be canonical exact identifiers"
            )
        return cls(
            source_ref,
            producer_system,
            producer_process_ref,
            values,
        )

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "DerivedCausalSource":
        row = _closed_object(
            value,
            required=(
                "source_ref",
                "producer_system",
                "producer_process_ref",
                "event_types",
            ),
            allowed=(
                "source_ref",
                "producer_system",
                "producer_process_ref",
                "event_types",
            ),
            context="derived causal source",
        )
        event_types = row["event_types"]
        if not isinstance(event_types, list):
            raise CausalContractError("derived source event_types must be an array")
        return cls.create(
            source_ref=row["source_ref"],
            producer_system=row["producer_system"],
            producer_process_ref=row["producer_process_ref"],
            event_types=event_types,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_ref": self.source_ref,
            "producer_system": self.producer_system,
            "producer_process_ref": self.producer_process_ref,
            "event_types": list(self.event_types),
        }


class DerivedCausalSourceRegistry:
    """Engine-owned source-to-producer registry for realized process outputs."""

    def __init__(self) -> None:
        self._sources: dict[str, DerivedCausalSource] = {}

    def register(self, source: DerivedCausalSource) -> None:
        if not isinstance(source, DerivedCausalSource):
            raise CausalContractError(
                "derived source registry requires DerivedCausalSource"
            )
        if source.source_ref in self._sources:
            raise CausalContractError(
                f"duplicate derived source_ref: {source.source_ref}"
            )
        self._sources[source.source_ref] = source

    def require(self, source_ref: str) -> DerivedCausalSource:
        try:
            return self._sources[source_ref]
        except KeyError as exc:
            raise CausalContractError(
                f"unknown derived source_ref: {source_ref}"
            ) from exc

    def sources(self) -> tuple[DerivedCausalSource, ...]:
        return tuple(self._sources[source_ref] for source_ref in sorted(self._sources))


@dataclass(frozen=True)
class RealizedCausalRecord:
    """One provenance row projected from a committed Event occurrence."""

    event_id: str
    event_type: str
    producer_system: str
    envelope: CausalEnvelope
    origin_kind: str
    derivation: CausalDerivation | None

    def __post_init__(self) -> None:
        if self.origin_kind not in _ORIGIN_KINDS:
            raise CausalContractError(f"unknown causal origin_kind: {self.origin_kind}")
        if self.origin_kind == "authored_exogenous" and self.derivation is not None:
            raise CausalContractError(
                "authored causal record cannot carry a derivation"
            )
        if self.origin_kind == "realized_process" and self.derivation is None:
            raise CausalContractError("realized process record requires a derivation")

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "producer_system": self.producer_system,
            "origin_kind": self.origin_kind,
            "envelope": self.envelope.as_dict(),
            "derivation": (
                self.derivation.as_dict() if self.derivation is not None else None
            ),
        }


class RealizedCausalLedger:
    """EventStore-rebuildable index over committed causal Event occurrences.

    The EventStore journal remains the only truth. This object validates and
    indexes stable authored/derived provenance in journal commit order.
    """

    def __init__(
        self,
        external_driver_plans: ExternalDriverPlanRegistry,
        derived_sources: DerivedCausalSourceRegistry,
    ) -> None:
        self.external_driver_plans = external_driver_plans
        self.derived_sources = derived_sources
        self._records: dict[str, RealizedCausalRecord] = {}
        self._event_ids: set[str] = set()
        self._base: RealizedCausalLedger | None = None
        self._base_count = 0
        # SHA-256 of the canonical JSON list up to (excluding) its closing ].
        # copy()+']' preserves the existing full-list digest byte for byte.
        self._digest_prefix = hashlib.sha256(b"[")

    def _check_base(self) -> None:
        if self._base is not None and len(self._base._records) != self._base_count:
            raise CausalContractError("causal validation fork has a stale committed base")

    def _find(self, node_ref: str) -> RealizedCausalRecord | None:
        self._check_base()
        record = self._records.get(node_ref)
        if record is None and self._base is not None:
            record = self._base._records.get(node_ref)
        return record

    def clone(self) -> "RealizedCausalLedger":
        """Fork the committed index in O(1) for transaction-local validation.

        A fork stores only new rows. It is valid until its base accepts a new
        extension; forks cannot themselves be forked or reused after acceptance.
        """
        if self._base is not None:
            raise CausalContractError("only a committed causal ledger can be forked")
        ledger = RealizedCausalLedger(
            self.external_driver_plans,
            self.derived_sources,
        )
        ledger._base = self
        ledger._base_count = len(self._records)
        ledger._digest_prefix = self._digest_prefix.copy()
        return ledger

    def accept(self, candidate: "RealizedCausalLedger") -> None:
        """Install an already validated journal extension, never undo a write."""
        if self._base is not None or candidate._base is not self:
            raise CausalContractError("causal extension belongs to a different base")
        candidate._check_base()
        self._records.update(candidate._records)
        self._event_ids.update(candidate._event_ids)
        self._digest_prefix = candidate._digest_prefix.copy()

    def extend_committed(
        self,
        committed_events: Iterable[Event],
    ) -> "RealizedCausalLedger":
        """Return a validated extension without mutating the committed index."""
        ledger = self.clone()
        for event in committed_events:
            ledger.append_committed(event)
        return ledger

    @classmethod
    def rebuild(
        cls,
        external_driver_plans: ExternalDriverPlanRegistry,
        derived_sources: DerivedCausalSourceRegistry,
        committed_events: Iterable[Event],
    ) -> "RealizedCausalLedger":
        ledger = cls(external_driver_plans, derived_sources)
        for event in committed_events:
            envelope = ledger._envelope_from_event(event)
            derivation = ledger._derivation_from_event(event)
            if envelope is None:
                if derivation is not None:
                    raise CausalContractError(
                        "committed derivation is missing its causal envelope"
                    )
                continue
            ledger.append_committed(event)
        return ledger

    @staticmethod
    def _envelope_from_event(event: Event) -> CausalEnvelope | None:
        values = {
            field_name: getattr(event, field_name, None)
            for field_name in CAUSAL_ENVELOPE_FIELDS
        }
        declaration_values = [
            values[field_name] for field_name in CAUSAL_ENVELOPE_FIELDS[:-1]
        ]
        if not any(declaration_values):
            return None
        envelope = CausalEnvelope.from_mapping(values)
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            raise CausalContractError(
                "committed causal event payload must be an object"
            )
        payload_envelope = causal_envelope_from_payload(payload)
        if payload_envelope != envelope:
            raise CausalContractError(
                "committed Event metadata does not match its payload envelope"
            )
        return envelope

    @staticmethod
    def _derivation_from_event(
        event: Event,
    ) -> CausalDerivation | None:
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            raise CausalContractError(
                "committed causal event payload must be an object"
            )
        payload_derivation = causal_derivation_from_payload(payload)
        event_derivation = getattr(event, "causal_derivation", None)
        if event_derivation is None:
            if payload_derivation is not None:
                raise CausalContractError(
                    "committed Event is missing payload derivation metadata"
                )
            return None
        if not isinstance(event_derivation, Mapping):
            raise CausalContractError(
                "committed Event causal_derivation must be an object"
            )
        metadata_derivation = CausalDerivation.from_mapping(event_derivation)
        if metadata_derivation != payload_derivation:
            raise CausalContractError(
                "committed Event metadata does not match its payload derivation"
            )
        return metadata_derivation

    def _derived_envelope(
        self,
        parent_causal_node_refs: Iterable[str],
        *,
        source_ref: str,
        derivation: CausalDerivation,
    ) -> CausalEnvelope:
        if isinstance(parent_causal_node_refs, str):
            raise CausalContractError("parent_causal_node_refs must be an array")
        parent_refs = _qualified_ref_array(
            tuple(parent_causal_node_refs),
            field_name="parent_causal_node_refs",
            item_field_name="parent_causal_node_ref",
        )
        parents = tuple(self.require(parent_ref) for parent_ref in parent_refs)
        graph_refs = {parent.envelope.causal_graph_ref for parent in parents}
        if len(graph_refs) != 1:
            raise CausalContractError(
                "derived parents must belong to one registered causal graph"
            )
        graph_ref = next(iter(graph_refs))
        owner = self.derived_sources.require(source_ref)
        if owner.producer_process_ref != derivation.producer_process_ref:
            raise CausalContractError(
                f"{source_ref}: derivation process does not own source"
            )
        if derivation.event_type not in owner.event_types:
            raise CausalContractError(
                f"{source_ref}: derived event_type is not registered to source"
            )

        root_refs = tuple(
            sorted(
                {
                    root_ref
                    for parent in parents
                    for root_ref in parent.envelope.root_causal_node_refs
                }
            )
        )
        correlation_refs = tuple(
            sorted(
                {
                    correlation_ref
                    for parent in parents
                    for correlation_ref in (parent.envelope.causal_correlation_refs)
                }
            )
        )
        identity = {
            "causal_graph_ref": graph_ref,
            "derivation": derivation.as_dict(),
            "parent_causal_node_refs": list(parent_refs),
            "source_ref": source_ref,
        }
        raw = json.dumps(
            identity,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        digest = hashlib.sha256(raw).hexdigest()[:20]
        graph_suffix = graph_ref.removeprefix("causal-graph:")
        return CausalEnvelope(
            causal_graph_ref=graph_ref,
            causal_node_ref=(f"causal-node:{graph_suffix}:realized:{digest}"),
            root_causal_node_refs=root_refs,
            parent_causal_node_refs=parent_refs,
            causal_correlation_refs=correlation_refs,
            source_ref=source_ref,
        )

    def derive_child(
        self,
        parent_causal_node_refs: Iterable[str],
        *,
        source_ref: str,
        derivation: CausalDerivation,
    ) -> CausalEnvelope:
        """Return the exact stable envelope for a typed process derivation."""
        if not isinstance(derivation, CausalDerivation):
            raise CausalContractError("derive_child requires a typed CausalDerivation")
        return self._derived_envelope(
            parent_causal_node_refs,
            source_ref=source_ref,
            derivation=derivation,
        )

    def _validate_parent_union(
        self,
        envelope: CausalEnvelope,
        *,
        origin_kind: str,
    ) -> None:
        node_ref = envelope.causal_node_ref
        is_root = envelope.root_causal_node_refs == (
            node_ref,
        ) and envelope.parent_causal_node_refs == (node_ref,)
        if is_root:
            if origin_kind != "authored_exogenous":
                raise CausalContractError("realized causal root must be authored")
            return

        parents: list[RealizedCausalRecord] = []
        for parent_ref in envelope.parent_causal_node_refs:
            parent = self._find(parent_ref)
            if parent is None:
                raise CausalContractError(
                    f"{node_ref}: parent causal node has not been realized: "
                    f"{parent_ref}"
                )
            if parent.envelope.causal_graph_ref != envelope.causal_graph_ref:
                raise CausalContractError(
                    f"{node_ref}: parent belongs to a different graph"
                )
            parents.append(parent)
        expected_roots = tuple(
            sorted(
                {
                    root_ref
                    for parent in parents
                    for root_ref in parent.envelope.root_causal_node_refs
                }
            )
        )
        expected_correlations = tuple(
            sorted(
                {
                    correlation_ref
                    for parent in parents
                    for correlation_ref in (parent.envelope.causal_correlation_refs)
                }
            )
        )
        if envelope.root_causal_node_refs != expected_roots:
            raise CausalContractError(
                f"{node_ref}: root causal node refs must equal the "
                "realized parent union"
            )
        if envelope.causal_correlation_refs != expected_correlations:
            raise CausalContractError(
                f"{node_ref}: causal correlation refs must equal the "
                "realized parent union"
            )
        for root_ref in expected_roots:
            root = self._find(root_ref)
            if (
                root is None
                or root.origin_kind != "authored_exogenous"
                or root.envelope.root_causal_node_refs != (root_ref,)
                or root.envelope.parent_causal_node_refs != (root_ref,)
            ):
                raise CausalContractError(
                    f"{node_ref}: causal root has not been realized: {root_ref}"
                )

    def append_committed(self, event: Event) -> RealizedCausalRecord:
        """Validate and index one EventStore-committed causal occurrence."""
        self._check_base()
        event_id = getattr(event, "event_id", None)
        if not isinstance(event_id, str) or not event_id:
            raise CausalContractError("committed causal event_id is required")
        if event_id in self._event_ids or (
            self._base is not None and event_id in self._base._event_ids
        ):
            raise CausalContractError(f"duplicate committed event_id: {event_id}")
        event_type = getattr(event, "type", None)
        if not isinstance(event_type, str) or not re.fullmatch(
            r"[A-Z][A-Za-z0-9]*", event_type
        ):
            raise CausalContractError(
                "committed causal event_type must be an exact identifier"
            )
        envelope = self._envelope_from_event(event)
        derivation = self._derivation_from_event(event)
        if envelope is None:
            raise CausalContractError(
                "committed event does not carry a causal envelope"
            )
        node_ref = envelope.causal_node_ref
        if self._find(node_ref) is not None:
            raise CausalContractError(f"duplicate realized causal_node_ref: {node_ref}")

        try:
            producer_system = producer_system_for_source(getattr(event, "source", ""))
        except (TypeError, ValueError) as exc:
            raise CausalContractError(
                f"committed causal Event.source is invalid: {exc}"
            ) from exc
        producer_system = _exact_system_identifier(
            producer_system, field_name="committed producer_system"
        )
        graph = self.external_driver_plans.require(envelope.causal_graph_ref)
        authored_node = self.external_driver_plans.node_or_none(
            envelope.causal_graph_ref, node_ref
        )

        if authored_node is not None:
            if derivation is not None:
                raise CausalContractError(
                    f"{node_ref}: authored event cannot carry a derivation"
                )
            source = self.external_driver_plans.require_source(
                envelope.causal_graph_ref, envelope.source_ref
            )
            if source.producer_system != producer_system:
                raise CausalContractError(
                    f"{envelope.source_ref}: producer "
                    f"{producer_system!r} does not own authored source"
                )
            authored_node = self.external_driver_plans.resolve_authored_envelope(
                envelope
            )
            if authored_node.event_type != event_type:
                raise CausalContractError(
                    f"{node_ref}: committed event_type does not match authored node"
                )
            expected_payload = {
                **authored_node.payload,
                **authored_node.envelope.as_dict(),
            }
            if event.payload != expected_payload:
                raise CausalContractError(
                    f"{node_ref}: committed payload does not match authored node"
                )
            origin_kind = "authored_exogenous"
        else:
            derived_prefix = (
                f"causal-node:{graph.graph_ref.removeprefix('causal-graph:')}:realized:"
            )
            if not node_ref.startswith(derived_prefix):
                raise CausalContractError(
                    f"{node_ref}: derived node must use its graph realized namespace"
                )
            if derivation is None:
                raise CausalContractError(
                    f"{node_ref}: realized process event requires derivation"
                )
            if derivation.event_type != event_type:
                raise CausalContractError(
                    f"{node_ref}: derivation event_type does not match event"
                )
            owner = self.derived_sources.require(envelope.source_ref)
            if owner.producer_system != producer_system:
                raise CausalContractError(
                    f"{envelope.source_ref}: producer "
                    f"{producer_system!r} does not own derived source"
                )
            expected = self._derived_envelope(
                envelope.parent_causal_node_refs,
                source_ref=envelope.source_ref,
                derivation=derivation,
            )
            if expected != envelope:
                raise CausalContractError(
                    f"{node_ref}: realized envelope does not match "
                    "deterministic derivation"
                )
            origin_kind = "realized_process"

        self._validate_parent_union(
            envelope,
            origin_kind=origin_kind,
        )
        record = RealizedCausalRecord(
            event_id=event_id,
            event_type=event_type,
            producer_system=producer_system,
            envelope=envelope,
            origin_kind=origin_kind,
            derivation=derivation,
        )
        encoded = json.dumps(
            record.as_dict(), ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        ).encode()
        if self._base_count + len(self._records):
            self._digest_prefix.update(b",")
        self._digest_prefix.update(encoded)
        self._records[node_ref] = record
        self._event_ids.add(event_id)
        return record

    def require(self, causal_node_ref: str) -> RealizedCausalRecord:
        record = self._find(causal_node_ref)
        if record is None:
            raise CausalContractError(
                f"causal node has not been realized: {causal_node_ref}"
            )
        return record

    def records(self) -> tuple[RealizedCausalRecord, ...]:
        self._check_base()
        base = tuple(self._base._records.values()) if self._base is not None else ()
        return base + tuple(self._records.values())

    def digest(self) -> str:
        self._check_base()
        digest = self._digest_prefix.copy()
        digest.update(b"]")
        return digest.hexdigest()
