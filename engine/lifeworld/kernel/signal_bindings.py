"""Compilation and matching for closed OperatingSignalBinding contracts."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Callable

from ..core.event_contracts import (
    EventContractRegistry,
    producer_system_for_source,
)
from ..core.events import ENGINE_VERSION
from .projection_safety import (
    ENGINE_INTERNAL_PROJECTION_KEYS,
    projection_path_is_engine_internal,
    strip_engine_internal_projection,
)


class BindingCompileError(ValueError):
    """A signal binding is unsafe, ambiguous, or references unknown contracts."""


_CLASSIFICATION_RANK = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "restricted": 3,
}
_WILDCARD = re.compile(r"[*?\[]")


def _strings(value: Any, label: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise BindingCompileError(f"{label} must be an array")
    result = tuple(str(item).strip() for item in value)
    if any(not item for item in result):
        raise BindingCompileError(f"{label} cannot contain empty values")
    if nonempty and not result:
        raise BindingCompileError(f"{label} cannot be empty")
    if len(set(result)) != len(result):
        raise BindingCompileError(f"{label} cannot contain duplicates")
    return result


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BindingCompileError(f"{label} must be an object")
    return deepcopy(value)


def _exact_keys(
    value: dict[str, Any],
    label: str,
    allowed: set[str],
    *,
    required: set[str] | None = None,
) -> None:
    required = allowed if required is None else required
    missing = sorted(required - set(value))
    extra = sorted(set(value) - allowed)
    if missing:
        raise BindingCompileError(
            f"{label} missing required fields: {', '.join(missing)}"
        )
    if extra:
        raise BindingCompileError(
            f"{label} contains unknown fields: {', '.join(extra)}"
        )


def _no_wildcards(values: tuple[str, ...], label: str) -> None:
    invalid = [value for value in values if _WILDCARD.search(value)]
    if invalid:
        raise BindingCompileError(
            f"{label} must contain exact identifiers; wildcards are forbidden: "
            + ", ".join(invalid)
        )


def _source_system(source: str) -> str:
    return producer_system_for_source(source)


def _path(value: dict[str, Any], path: str) -> Any:
    parts = path.split(".")
    current: Any = value
    for part in parts:
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _predicate_matches(predicate: dict[str, Any], event: dict[str, Any]) -> bool:
    path = str(predicate.get("path", ""))
    if not path.startswith(("event.", "payload.")):
        raise BindingCompileError(f"invalid predicate path: {path!r}")
    actual = _path(
        {"event": event, "payload": event.get("payload") or {}},
        path,
    )
    expected = predicate.get("value")
    operator = str(predicate.get("operator", ""))
    if operator == "eq":
        return actual == expected
    if operator == "not_eq":
        return actual != expected
    if operator == "in":
        return isinstance(expected, (list, tuple, set)) and actual in expected
    if operator == "contains":
        return isinstance(actual, (str, list, tuple, set, dict)) and expected in actual
    if operator == "starts_with":
        return isinstance(actual, str) and actual.startswith(str(expected))
    if operator == "matches":
        return (
            isinstance(actual, str) and re.fullmatch(str(expected), actual) is not None
        )
    if operator in {"lt", "lte", "gt", "gte"}:
        try:
            if operator == "lt":
                return actual < expected
            if operator == "lte":
                return actual <= expected
            if operator == "gt":
                return actual > expected
            return actual >= expected
        except TypeError:
            return False
    raise BindingCompileError(f"unsupported predicate operator: {operator!r}")


@dataclass(frozen=True)
class SignalSource:
    source_systems: tuple[str, ...]
    event_types: tuple[str, ...]
    event_categories: tuple[str, ...]
    payload_schema_ids: tuple[str, ...]


@dataclass(frozen=True)
class CompiledSignalBinding:
    binding_id: str
    consumer_kind: str
    consumer_ref: str
    consumer_id: str
    actor_id: str
    organization_ref: str | None
    institution_ref: str | None
    policy_ref: str | None
    sources: tuple[SignalSource, ...]
    scope: dict[str, tuple[str, ...]]
    predicates: tuple[dict[str, Any], ...]
    purpose: str
    classification_ceiling: str
    delivery_mode: str
    delay_sec: int
    ttl_sec: int
    debounce_sec: int
    aggregation: dict[str, Any]
    transform_id: str
    output_schema_id: str
    target_view_key: str
    field_allowlist: tuple[str, ...]
    field_denylist: tuple[str, ...]
    enabled: bool
    active_from_sec: int
    active_until_sec: int | None
    provenance: dict[str, Any]

    def matches(self, event: dict[str, Any], now_sec: int) -> bool:
        if not self.enabled or now_sec < self.active_from_sec:
            return False
        if self.active_until_sec is not None and now_sec >= self.active_until_sec:
            return False
        event_type = str(event.get("type", ""))
        category = str(event.get("category", ""))
        schema_id = str(event.get("schema_id", ""))
        producer = _source_system(str(event.get("source", "")))
        if not any(
            event_type in source.event_types
            and (not source.event_categories or category in source.event_categories)
            and schema_id in source.payload_schema_ids
            and producer in source.source_systems
            for source in self.sources
        ):
            return False
        audience = event.get("audience")
        if not isinstance(audience, dict):
            return False
        classification = str(audience.get("classification", "restricted"))
        if (
            _CLASSIFICATION_RANK.get(classification, 99)
            > _CLASSIFICATION_RANK[self.classification_ceiling]
        ):
            return False
        if not self._scope_matches(audience):
            return False
        return all(_predicate_matches(row, event) for row in self.predicates)

    def _scope_matches(self, audience: dict[str, Any]) -> bool:
        dimensions = (
            "area_refs",
            "jurisdiction_refs",
            "organization_refs",
            "institution_refs",
            "subject_refs",
            "route_refs",
        )
        # An audience can omit dimensions irrelevant to an event (public
        # weather has an area but no organization). Every dimension present
        # on both sides must match; one matching area must never mask a
        # conflicting organization or subject.
        constrained = False
        comparable = False
        for name in dimensions:
            expected = set(self.scope.get(name, ()))
            if not expected:
                continue
            constrained = True
            actual = set(str(item) for item in audience.get(name, ()))
            if not actual:
                continue
            comparable = True
            if not expected & actual:
                return False
        patterns = self.scope.get("resource_patterns", ())
        if patterns:
            constrained = True
            resources = tuple(str(item) for item in audience.get("resource_refs", ()))
            if resources:
                comparable = True
                if not any(
                    fnmatchcase(resource, pattern)
                    for resource in resources
                    for pattern in patterns
                ):
                    return False
        if constrained:
            return comparable
        return bool(audience.get("public", False))

    def project(
        self,
        event: dict[str, Any],
        transform: Callable[[dict[str, Any], "CompiledSignalBinding"], dict[str, Any]],
    ) -> dict[str, Any]:
        payload = transform(deepcopy(event), self)
        if not isinstance(payload, dict):
            raise BindingCompileError(
                f"{self.transform_id}: projection transform must return an object"
            )
        payload = strip_engine_internal_projection(payload)
        if self.field_allowlist:
            payload = {
                key: value
                for key, value in payload.items()
                if key in self.field_allowlist
            }
        for field_name in self.field_denylist:
            payload.pop(field_name, None)
        return {
            self.target_view_key: payload,
            "_binding": {
                "binding_id": self.binding_id,
                "purpose": self.purpose,
                "output_schema_id": self.output_schema_id,
                "source_event_id": str(event.get("event_id", "")),
                "source_schema_id": str(event.get("schema_id", "")),
                "provenance": deepcopy(self.provenance),
            },
        }


ProjectionTransform = Callable[
    [dict[str, Any], CompiledSignalBinding],
    dict[str, Any],
]


class ProjectionTransformRegistry:
    def __init__(self) -> None:
        self._items: dict[str, ProjectionTransform] = {}
        self.register("projection.event-payload", self._event_payload)

    def register(self, transform_id: str, transform: ProjectionTransform) -> None:
        if not transform_id or transform_id in self._items:
            raise BindingCompileError(
                f"duplicate or empty projection transform: {transform_id!r}"
            )
        self._items[transform_id] = transform

    def require(self, transform_id: str) -> ProjectionTransform:
        try:
            return self._items[transform_id]
        except KeyError as exc:
            raise BindingCompileError(
                f"unknown closed projection transform: {transform_id}"
            ) from exc

    @staticmethod
    def _event_payload(
        event: dict[str, Any],
        binding: CompiledSignalBinding,
    ) -> dict[str, Any]:
        del binding
        return deepcopy(event.get("payload") or {})


class SignalBindingCompiler:
    """Compile the machine schema into an exact, executable subscription."""

    _CONSUMER_KINDS = {
        "actor_policy",
        "institution_process",
        "organization_read_model",
        "app_read_model",
    }

    def __init__(
        self,
        contracts: EventContractRegistry,
        transforms: ProjectionTransformRegistry,
    ) -> None:
        self.contracts = contracts
        self.transforms = transforms

    def compile(
        self,
        declaration: dict[str, Any],
        *,
        consumer_id: str,
        actor_id: str,
        role_refs: tuple[str, ...] = (),
        authority_permissions: tuple[str, ...] = (),
        derived_scope: dict[str, tuple[str, ...]] | None = None,
    ) -> CompiledSignalBinding:
        value = _object(declaration, "OperatingSignalBinding")
        _exact_keys(
            value,
            "OperatingSignalBinding",
            {
                "engine_version",
                "schema_id",
                "binding_id",
                "consumer",
                "sources",
                "scope",
                "access",
                "delivery",
                "projection",
                "lifecycle",
                "provenance",
            },
        )
        if value.get("engine_version") != ENGINE_VERSION:
            raise BindingCompileError(f"engine_version must be {ENGINE_VERSION}")
        if value.get("schema_id") != "lifeworld.operating-signal-binding":
            raise BindingCompileError(
                "schema_id must be lifeworld.operating-signal-binding"
            )
        binding_id = str(value.get("binding_id", "")).strip()
        if not binding_id or not consumer_id or not actor_id:
            raise BindingCompileError(
                "binding_id, consumer_id, and actor_id are required"
            )

        consumer = _object(value.get("consumer"), "consumer")
        _exact_keys(
            consumer,
            "consumer",
            {
                "kind",
                "ref",
                "organization_ref",
                "institution_ref",
                "policy_ref",
            },
            required={"kind", "ref", "policy_ref"},
        )
        consumer_kind = str(consumer.get("kind", ""))
        if consumer_kind not in self._CONSUMER_KINDS:
            raise BindingCompileError(f"invalid consumer kind: {consumer_kind}")
        consumer_ref = str(consumer.get("ref", "")).strip()
        if not consumer_ref:
            raise BindingCompileError("consumer.ref is required")

        sources_value = value.get("sources")
        if not isinstance(sources_value, list) or not sources_value:
            raise BindingCompileError("sources must be a non-empty array")
        sources: list[SignalSource] = []
        for index, row in enumerate(sources_value):
            source = _object(row, f"sources[{index}]")
            _exact_keys(
                source,
                f"sources[{index}]",
                {
                    "source_systems",
                    "event_types",
                    "event_categories",
                    "payload_schema_ids",
                },
            )
            source_systems = _strings(
                source.get("source_systems"),
                f"sources[{index}].source_systems",
                nonempty=True,
            )
            event_types = _strings(
                source.get("event_types"),
                f"sources[{index}].event_types",
                nonempty=True,
            )
            event_categories = _strings(
                source.get("event_categories"),
                f"sources[{index}].event_categories",
            )
            schema_ids = _strings(
                source.get("payload_schema_ids"),
                f"sources[{index}].payload_schema_ids",
                nonempty=True,
            )
            _no_wildcards(source_systems, "source_systems")
            _no_wildcards(event_types, "event_types")
            _no_wildcards(schema_ids, "payload_schema_ids")
            for event_type in event_types:
                contract = self.contracts.require(event_type)
                if not contract.projectable:
                    raise BindingCompileError(f"{event_type}: event is not projectable")
                if contract.producer_systems and not set(source_systems) & set(
                    contract.producer_systems
                ):
                    raise BindingCompileError(
                        f"{event_type}: source_systems do not include an "
                        f"approved producer from {contract.producer_systems}"
                    )
                if contract.schema_id not in schema_ids:
                    raise BindingCompileError(
                        f"{event_type}: payload_schema_ids must contain "
                        f"{contract.schema_id}"
                    )
                if event_categories and not set(event_categories) & set(
                    contract.categories
                ):
                    raise BindingCompileError(
                        f"{event_type}: category does not match event contract"
                    )
            sources.append(
                SignalSource(
                    source_systems,
                    event_types,
                    event_categories,
                    schema_ids,
                )
            )

        scope_value = _object(value.get("scope"), "scope")
        _exact_keys(
            scope_value,
            "scope",
            {
                "mode",
                "area_refs",
                "jurisdiction_refs",
                "organization_refs",
                "institution_refs",
                "subject_refs",
                "route_refs",
                "resource_patterns",
                "derive",
                "predicates",
            },
        )
        mode = str(scope_value.get("mode", ""))
        if mode not in {"explicit", "derived", "hybrid"}:
            raise BindingCompileError(f"invalid scope mode: {mode}")
        scope: dict[str, tuple[str, ...]] = {}
        for name in (
            "area_refs",
            "jurisdiction_refs",
            "organization_refs",
            "institution_refs",
            "subject_refs",
            "route_refs",
            "resource_patterns",
        ):
            scope[name] = _strings(scope_value.get(name), f"scope.{name}")
        if "*" in scope["resource_patterns"]:
            raise BindingCompileError(
                "scope.resource_patterns cannot contain an unbounded '*'"
            )
        derivations_value = scope_value.get("derive")
        if not isinstance(derivations_value, list) or len(derivations_value) > 64:
            raise BindingCompileError("scope.derive must be an array of at most 64")
        derivations = []
        for index, row in enumerate(derivations_value):
            derivation = _object(row, f"scope.derive[{index}]")
            _exact_keys(
                derivation,
                f"scope.derive[{index}]",
                {"from_ref", "relation", "target_dimension"},
            )
            if not str(derivation["from_ref"]).strip():
                raise BindingCompileError("scope derivation from_ref is required")
            if derivation["relation"] not in {
                "located_in",
                "service_area",
                "jurisdiction",
                "owns",
                "operates",
                "provides",
                "route_origin",
                "route_destination",
                "route_edges",
            }:
                raise BindingCompileError("unsupported scope derivation relation")
            if derivation["target_dimension"] not in scope:
                raise BindingCompileError("invalid scope derivation target_dimension")
            derivations.append(derivation)
        if mode == "explicit" and derivations:
            raise BindingCompileError("explicit scope cannot declare derivations")
        if mode in {"derived", "hybrid"}:
            if derived_scope is None:
                raise BindingCompileError(
                    "derived/hybrid scope requires a trusted scope resolver"
                )
            for name, values in derived_scope.items():
                if name not in scope:
                    continue
                scope[name] = tuple(dict.fromkeys((*scope[name], *values)))
            for derivation in derivations:
                target = str(derivation["target_dimension"])
                if not scope.get(target):
                    raise BindingCompileError(
                        f"trusted scope resolver produced no values for {target}"
                    )
        predicates_value = scope_value.get("predicates")
        if not isinstance(predicates_value, list):
            raise BindingCompileError("scope.predicates must be an array")
        predicates = tuple(_object(row, "scope.predicate") for row in predicates_value)
        if len(predicates) > 64:
            raise BindingCompileError("scope.predicates supports at most 64 rows")
        for predicate in predicates:
            _exact_keys(predicate, "scope.predicate", {"path", "operator", "value"})
            if projection_path_is_engine_internal(str(predicate.get("path", ""))):
                raise BindingCompileError(
                    "scope predicates cannot condition on engine-internal causal fields"
                )
            _predicate_matches(
                predicate,
                {"event": {}, "payload": {}, "type": "", "category": ""},
            )

        access = _object(value.get("access"), "access")
        _exact_keys(
            access,
            "access",
            {
                "purpose",
                "classification_ceiling",
                "required_role_refs",
                "required_authority_permissions",
            },
        )
        purpose = str(access.get("purpose", "")).strip()
        ceiling = str(access.get("classification_ceiling", ""))
        if not purpose or ceiling not in _CLASSIFICATION_RANK:
            raise BindingCompileError(
                "access purpose and valid classification_ceiling are required"
            )
        required_roles = set(
            _strings(access.get("required_role_refs"), "access.required_role_refs")
        )
        required_permissions = set(
            _strings(
                access.get("required_authority_permissions"),
                "access.required_authority_permissions",
            )
        )
        if not required_roles.issubset(role_refs):
            raise BindingCompileError(
                "binding consumer lacks required role refs: "
                + ", ".join(sorted(required_roles - set(role_refs)))
            )
        if not required_permissions.issubset(authority_permissions):
            raise BindingCompileError(
                "binding consumer lacks required authority permissions: "
                + ", ".join(sorted(required_permissions - set(authority_permissions)))
            )

        delivery = _object(value.get("delivery"), "delivery")
        _exact_keys(
            delivery,
            "delivery",
            {"mode", "delay_sec", "ttl_sec", "debounce_sec", "aggregation"},
        )
        delivery_mode = str(delivery.get("mode", ""))
        if delivery_mode not in {"trigger", "context", "materialize"}:
            raise BindingCompileError(f"invalid delivery mode: {delivery_mode}")
        delay_sec = int(delivery.get("delay_sec", -1))
        ttl_sec = int(delivery.get("ttl_sec", 0))
        debounce_sec = int(delivery.get("debounce_sec", -1))
        if delay_sec < 0 or ttl_sec <= 0 or debounce_sec < 0:
            raise BindingCompileError("delivery times are invalid")
        aggregation = _object(delivery.get("aggregation"), "delivery.aggregation")
        _exact_keys(
            aggregation,
            "delivery.aggregation",
            {"kind", "window_sec", "group_by_paths", "value_path"},
        )
        aggregation_kind = str(aggregation.get("kind", ""))
        if aggregation_kind not in {
            "none",
            "latest",
            "count",
            "sum",
            "average",
            "minimum",
            "maximum",
        }:
            raise BindingCompileError(f"invalid aggregation kind: {aggregation_kind}")
        window_raw = aggregation.get("window_sec")
        if window_raw is not None and int(window_raw) <= 0:
            raise BindingCompileError("aggregation.window_sec must be positive or null")
        group_by_paths = _strings(
            aggregation.get("group_by_paths"),
            "delivery.aggregation.group_by_paths",
        )
        if any(not path.startswith(("event.", "payload.")) for path in group_by_paths):
            raise BindingCompileError(
                "aggregation group paths must be event/payload paths"
            )
        if any(projection_path_is_engine_internal(path) for path in group_by_paths):
            raise BindingCompileError(
                "aggregation cannot group by engine-internal causal fields"
            )
        value_path_raw = aggregation.get("value_path")
        value_path = str(value_path_raw).strip() if value_path_raw is not None else None
        if aggregation_kind in {"sum", "average", "minimum", "maximum"} and (
            not value_path or not value_path.startswith(("event.", "payload."))
        ):
            raise BindingCompileError(
                f"{aggregation_kind} aggregation requires an event/payload value_path"
            )
        if value_path and projection_path_is_engine_internal(value_path):
            raise BindingCompileError(
                "aggregation cannot read an engine-internal causal field"
            )
        aggregation = {
            "kind": aggregation_kind,
            "window_sec": int(window_raw) if window_raw is not None else None,
            "group_by_paths": group_by_paths,
            "value_path": value_path,
        }

        projection = _object(value.get("projection"), "projection")
        _exact_keys(
            projection,
            "projection",
            {
                "transform_id",
                "output_schema_id",
                "target_view_key",
                "field_allowlist",
                "field_denylist",
            },
        )
        transform_id = str(projection.get("transform_id", "")).strip()
        self.transforms.require(transform_id)
        output_schema_id = str(projection.get("output_schema_id", "")).strip()
        target_view_key = str(projection.get("target_view_key", "")).strip()
        if not output_schema_id or not target_view_key:
            raise BindingCompileError(
                "projection output_schema_id and target_view_key are required"
            )
        if target_view_key in ENGINE_INTERNAL_PROJECTION_KEYS:
            raise BindingCompileError(
                "projection target_view_key cannot name an engine-internal field"
            )
        allowlist = _strings(
            projection.get("field_allowlist"), "projection.field_allowlist"
        )
        if set(allowlist) & ENGINE_INTERNAL_PROJECTION_KEYS:
            raise BindingCompileError(
                "projection field_allowlist cannot include engine-internal fields"
            )
        denylist = _strings(
            projection.get("field_denylist"), "projection.field_denylist"
        )
        if set(allowlist) & set(denylist):
            raise BindingCompileError("projection field allowlist and denylist overlap")

        lifecycle = _object(value.get("lifecycle"), "lifecycle")
        _exact_keys(
            lifecycle,
            "lifecycle",
            {"enabled", "active_from_sec", "active_until_sec"},
        )
        active_from = int(lifecycle.get("active_from_sec", -1))
        active_until_raw = lifecycle.get("active_until_sec")
        active_until = int(active_until_raw) if active_until_raw is not None else None
        if active_from < 0 or (
            active_until is not None and active_until <= active_from
        ):
            raise BindingCompileError("binding lifecycle window is invalid")

        provenance = _object(value.get("provenance"), "provenance")
        _exact_keys(
            provenance,
            "provenance",
            {"declared_by", "source_package_ref", "reason"},
        )
        if provenance.get("declared_by") not in {
            "engine",
            "world_data_pack",
            "task_package",
            "app_package",
        }:
            raise BindingCompileError("invalid provenance.declared_by")
        if not all(
            str(provenance.get(name, "")).strip()
            for name in ("declared_by", "source_package_ref", "reason")
        ):
            raise BindingCompileError("binding provenance is incomplete")

        return CompiledSignalBinding(
            binding_id=binding_id,
            consumer_kind=consumer_kind,
            consumer_ref=consumer_ref,
            consumer_id=consumer_id,
            actor_id=actor_id,
            organization_ref=consumer.get("organization_ref"),
            institution_ref=consumer.get("institution_ref"),
            policy_ref=consumer.get("policy_ref"),
            sources=tuple(sources),
            scope=scope,
            predicates=predicates,
            purpose=purpose,
            classification_ceiling=ceiling,
            delivery_mode=delivery_mode,
            delay_sec=delay_sec,
            ttl_sec=ttl_sec,
            debounce_sec=debounce_sec,
            aggregation=aggregation,
            transform_id=transform_id,
            output_schema_id=output_schema_id,
            target_view_key=target_view_key,
            field_allowlist=allowlist,
            field_denylist=denylist,
            enabled=bool(lifecycle.get("enabled", False)),
            active_from_sec=active_from,
            active_until_sec=active_until,
            provenance=provenance,
        )
