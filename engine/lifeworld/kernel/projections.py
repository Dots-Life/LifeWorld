"""Source-specific observations, delivery delay, app caches, and actor beliefs."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from typing import Any, Callable

from ..core.event_contracts import EventContractRegistry
from .projection_safety import (
    ENGINE_INTERNAL_PROJECTION_KEYS,
    contains_engine_internal_projection_key,
    strip_engine_internal_projection,
)
from .signal_bindings import (
    BindingCompileError,
    CompiledSignalBinding,
    ProjectionTransformRegistry,
    SignalBindingCompiler,
    SignalSource,
)


@dataclass(frozen=True)
class ProjectionPolicy:
    source_id: str = "kernel"
    refresh_delay_sec: int = 0
    ttl_sec: int = 300
    authority: float = 1.0
    confidence: float = 1.0
    allowed_fields: tuple[str, ...] = ()
    denied_fields: tuple[str, ...] = ()
    max_results: int | None = None
    include_metadata: bool = False

    @classmethod
    def from_constraints(cls, constraints: dict[str, Any]) -> "ProjectionPolicy":
        value = dict(constraints.get("observation") or {})
        return cls(
            source_id=str(value.get("source_id", "kernel")),
            refresh_delay_sec=max(0, int(value.get("refresh_delay_sec", 0))),
            ttl_sec=max(0, int(value.get("ttl_sec", 300))),
            authority=max(0.0, min(1.0, float(value.get("authority", 1.0)))),
            confidence=max(0.0, min(1.0, float(value.get("confidence", 1.0)))),
            allowed_fields=tuple(value.get("allowed_fields") or ()),
            denied_fields=tuple(value.get("denied_fields") or ()),
            max_results=(
                max(0, int(value["max_results"]))
                if value.get("max_results") is not None
                else None
            ),
            include_metadata=bool(value.get("include_metadata", False)),
        )


@dataclass
class ObservationRecord:
    observation_id: str
    consumer_id: str
    actor_id: str
    topic: str
    source_id: str
    payload: dict[str, Any]
    truth_at_sec: int
    published_at_sec: int
    delivered_at_sec: int
    expires_at_sec: int | None
    authority: float
    confidence: float
    truth_revision: int | None
    stale: bool = False
    noticed: bool = False


@dataclass
class PendingProjection:
    due_sec: int
    record: ObservationRecord
    sink: str
    cache_key: str


@dataclass(frozen=True)
class ActorEventRoute:
    consumer_id: str
    actor_id: str
    event_types: tuple[str, ...]
    source_id: str
    delay_sec: int = 0
    ttl_sec: int = 86400
    authority: float = 1.0
    confidence: float = 1.0
    allowed_fields: tuple[str, ...] = ()
    denied_fields: tuple[str, ...] = ()
    subject_refs: tuple[str, ...] = ()
    area_refs: tuple[str, ...] = ()
    jurisdiction_refs: tuple[str, ...] = ()
    organization_refs: tuple[str, ...] = ()
    institution_refs: tuple[str, ...] = ()
    route_refs: tuple[str, ...] = ()
    resource_patterns: tuple[str, ...] = ()
    allow_public: bool = True


class ProjectionHost:
    """The only app/actor read path from kernel truth to visible observations."""

    def __init__(self, clock, contracts: EventContractRegistry) -> None:
        self.clock = clock
        self.contracts = contracts
        self.transforms = ProjectionTransformRegistry()
        self.binding_compiler = SignalBindingCompiler(contracts, self.transforms)
        self._cache: dict[str, ObservationRecord] = {}
        self._pending: list[PendingProjection] = []
        self._inboxes: dict[str, list[ObservationRecord]] = {}
        self._beliefs: dict[str, dict[str, ObservationRecord]] = {}
        self._actor_routes: list[ActorEventRoute] = []
        self._bindings: dict[str, CompiledSignalBinding] = {}
        self._binding_samples: dict[str, list[dict[str, Any]]] = {}
        self._sequence = 0

    def query(
        self,
        *,
        consumer_id: str,
        actor_id: str,
        capability: str,
        payload: dict[str, Any],
        resource_ref: str,
        constraints: dict[str, Any],
        loader: Callable[[], dict[str, Any]],
        truth_revision: int,
        cache_result: Callable[[], bool] = lambda: True,
    ) -> dict[str, Any]:
        now = self.clock.seconds()
        self.deliver_due(now)
        policy = ProjectionPolicy.from_constraints(constraints)
        cache_key = self._cache_key(
            consumer_id,
            actor_id,
            capability,
            payload,
            resource_ref,
            policy,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            cached.stale = (
                cached.expires_at_sec is not None and now >= cached.expires_at_sec
            )
            if cached.truth_revision == int(truth_revision) and not cached.stale:
                return self._present(cached, include_metadata=policy.include_metadata)

        pending = next(
            (
                row
                for row in self._pending
                if row.sink == "query_cache" and row.cache_key == cache_key
            ),
            None,
        )
        # A refresh is one request for a snapshot. Repeated polling cannot keep
        # moving its delivery deadline or execute the loader on every keystroke.
        # Commits within the same simulation instant may coalesce before send.
        if pending is not None and (
            pending.record.truth_revision == int(truth_revision)
            or pending.record.truth_at_sec < now
        ):
            if cached is not None:
                cached.stale = True
                return self._present(cached, include_metadata=policy.include_metadata)
            return {
                "pending": True,
                "available_at_sec": pending.record.delivered_at_sec,
                "source_id": policy.source_id,
            }

        truth = self._shape(loader(), policy)
        if not cache_result():
            # Login session delivery is an immediate private client response;
            # bearer credentials must never enter observations or pending cuts.
            if policy.refresh_delay_sec:
                raise ValueError("credential responses cannot use delayed observations")
            self._cache.pop(cache_key, None)
            return deepcopy(truth)
        record = self._record(
            consumer_id,
            actor_id,
            capability,
            policy.source_id,
            truth,
            now,
            now + policy.refresh_delay_sec,
            policy.ttl_sec,
            policy.authority,
            policy.confidence,
            truth_revision=int(truth_revision),
        )
        if policy.refresh_delay_sec > 0:
            pending = next(
                (
                    row
                    for row in self._pending
                    if row.sink == "query_cache" and row.cache_key == cache_key
                ),
                None,
            )
            if pending is None or pending.record.truth_revision != int(truth_revision):
                if pending is not None:
                    self._pending.remove(pending)
                pending = PendingProjection(
                    record.delivered_at_sec, record, "query_cache", cache_key
                )
                self._pending.append(pending)
            if cached is not None:
                cached.stale = True
                return self._present(cached, include_metadata=policy.include_metadata)
            return {
                "pending": True,
                "available_at_sec": pending.record.delivered_at_sec,
                "source_id": policy.source_id,
            }

        self._cache[cache_key] = record
        return self._present(record, include_metadata=policy.include_metadata)

    def install_actor_route(
        self,
        consumer_id: str,
        actor_id: str,
        event_types: tuple[str, ...],
        *,
        source_id: str,
        delay_sec: int = 0,
        ttl_sec: int = 86400,
        authority: float = 1.0,
        confidence: float = 1.0,
        allowed_fields: tuple[str, ...] = (),
        denied_fields: tuple[str, ...] = (),
        subject_refs: tuple[str, ...] = (),
        area_refs: tuple[str, ...] = (),
        jurisdiction_refs: tuple[str, ...] = (),
        organization_refs: tuple[str, ...] = (),
        institution_refs: tuple[str, ...] = (),
        route_refs: tuple[str, ...] = (),
        resource_patterns: tuple[str, ...] = (),
        allow_public: bool = True,
    ) -> None:
        exact_types = tuple(event_types)
        if not exact_types or len(set(exact_types)) != len(exact_types):
            raise BindingCompileError(
                "Actor event route requires unique exact event types"
            )
        for event_type in exact_types:
            if not event_type or any(char in event_type for char in "*?["):
                raise BindingCompileError(
                    "Actor event routes require exact non-empty event types"
                )
            contract = self.contracts.require(event_type)
            if not contract.projectable:
                raise BindingCompileError(f"{event_type}: event is not projectable")
        if int(delay_sec) < 0 or int(ttl_sec) < 0:
            raise BindingCompileError(
                "Actor event route delay_sec and ttl_sec must be non-negative"
            )
        if not 0.0 <= float(authority) <= 1.0:
            raise BindingCompileError(
                "Actor event route authority must be between 0 and 1"
            )
        if not 0.0 <= float(confidence) <= 1.0:
            raise BindingCompileError(
                "Actor event route confidence must be between 0 and 1"
            )
        resource_scope = tuple(resource_patterns)
        if "*" in resource_scope:
            raise BindingCompileError(
                "Actor event route cannot use an unbounded resource pattern"
            )
        self._actor_routes.append(
            ActorEventRoute(
                consumer_id=consumer_id,
                actor_id=actor_id,
                event_types=exact_types,
                source_id=source_id,
                delay_sec=int(delay_sec),
                ttl_sec=int(ttl_sec),
                authority=float(authority),
                confidence=float(confidence),
                allowed_fields=tuple(allowed_fields),
                denied_fields=tuple(denied_fields),
                subject_refs=tuple(subject_refs),
                area_refs=tuple(area_refs),
                jurisdiction_refs=tuple(jurisdiction_refs),
                organization_refs=tuple(organization_refs),
                institution_refs=tuple(institution_refs),
                route_refs=tuple(route_refs),
                resource_patterns=resource_scope,
                allow_public=bool(allow_public),
            )
        )

    def install_binding(
        self,
        declaration: dict[str, Any],
        *,
        consumer_id: str,
        actor_id: str,
        role_refs: tuple[str, ...] = (),
        authority_permissions: tuple[str, ...] = (),
        derived_scope: dict[str, tuple[str, ...]] | None = None,
    ) -> CompiledSignalBinding:
        binding = self.binding_compiler.compile(
            declaration,
            consumer_id=consumer_id,
            actor_id=actor_id,
            role_refs=role_refs,
            authority_permissions=authority_permissions,
            derived_scope=derived_scope,
        )
        if binding.binding_id in self._bindings:
            raise BindingCompileError(
                f"duplicate installed binding: {binding.binding_id}"
            )
        self._bindings[binding.binding_id] = binding
        return binding

    def remove_binding(self, binding_id: str) -> bool:
        removed = self._bindings.pop(binding_id, None) is not None
        prefix = f"binding:{binding_id}:"
        self._binding_samples = {
            key: value
            for key, value in self._binding_samples.items()
            if not key.startswith(prefix)
        }
        if removed:
            self._pending = [
                row for row in self._pending if not row.cache_key.startswith(prefix)
            ]
        return removed

    def bindings(self) -> tuple[CompiledSignalBinding, ...]:
        return tuple(self._bindings[key] for key in sorted(self._bindings))

    def publish_observation(
        self,
        *,
        consumer_id: str,
        actor_id: str,
        topic: str,
        payload: dict[str, Any],
        source_id: str,
        delay_sec: int = 0,
        ttl_sec: int = 86400,
        authority: float = 1.0,
        confidence: float = 1.0,
        truth_at_sec: int | None = None,
    ) -> str:
        """Publish an already-scoped observation from a trusted adapter."""
        now = self.clock.seconds()
        due = now + max(0, int(delay_sec))
        record = self._record(
            consumer_id,
            actor_id,
            topic,
            source_id,
            deepcopy(payload),
            now if truth_at_sec is None else int(truth_at_sec),
            due,
            max(0, int(ttl_sec)),
            authority,
            confidence,
            truth_revision=None,
        )
        self._pending.append(PendingProjection(due, record, "actor_inbox", ""))
        return record.observation_id

    def on_committed_events(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            event_type = str(event.get("type", ""))
            contract = self.contracts.get(event_type)
            if contract is None or not contract.projectable:
                continue
            for route in self._actor_routes:
                if event_type not in route.event_types:
                    continue
                payload = deepcopy(event.get("payload") or {})
                if not self._visible(event, route):
                    continue
                if route.allowed_fields:
                    payload = {
                        key: value
                        for key, value in payload.items()
                        if key in route.allowed_fields
                    }
                for field_name in route.denied_fields:
                    payload.pop(field_name, None)
                truth_at = int(event.get("at_sec", self.clock.seconds()))
                due = self.clock.seconds() + route.delay_sec
                record = self._record(
                    route.consumer_id,
                    route.actor_id,
                    event_type,
                    route.source_id,
                    payload,
                    truth_at,
                    due,
                    route.ttl_sec,
                    route.authority,
                    route.confidence,
                )
                self._pending.append(PendingProjection(due, record, "actor_inbox", ""))
            for binding in self._bindings.values():
                if not binding.matches(event, self.clock.seconds()):
                    continue
                payload, cache_key = self._project_binding(binding, event)
                truth_at = int(event.get("at_sec", self.clock.seconds()))
                due = self.clock.seconds() + binding.delay_sec + binding.debounce_sec
                if binding.debounce_sec:
                    self._pending = [
                        row for row in self._pending if row.cache_key != cache_key
                    ]
                record = self._record(
                    binding.consumer_id,
                    binding.actor_id,
                    binding.target_view_key,
                    cache_key,
                    payload,
                    truth_at,
                    due,
                    binding.ttl_sec,
                    1.0,
                    1.0,
                )
                self._pending.append(
                    PendingProjection(due, record, "actor_inbox", cache_key)
                )

    @staticmethod
    def _event_path(event: dict[str, Any], path: str) -> Any:
        root = {"event": event, "payload": event.get("payload") or {}}
        current: Any = root
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return None
            current = current[part]
        return current

    def _project_binding(
        self,
        binding: CompiledSignalBinding,
        event: dict[str, Any],
    ) -> tuple[dict[str, Any], str]:
        transform = self.transforms.require(binding.transform_id)
        projected = binding.project(event, transform)
        aggregation = binding.aggregation
        group_paths = tuple(aggregation.get("group_by_paths") or ())
        group_values = tuple(self._event_path(event, path) for path in group_paths)
        group_digest = hashlib.sha256(
            json.dumps(
                group_values,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()[:16]
        cache_key = f"binding:{binding.binding_id}:{group_digest}"
        kind = str(aggregation.get("kind", "none"))
        if kind in {"none", "latest"}:
            return projected, cache_key

        sample_key = cache_key
        truth_at = int(event.get("at_sec", self.clock.seconds()))
        value = None
        if kind != "count":
            value = self._event_path(event, str(aggregation["value_path"]))
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise BindingCompileError(
                    f"{binding.binding_id}: aggregation value must be numeric"
                )
            value = float(value)
        samples = self._binding_samples.setdefault(sample_key, [])
        samples.append(
            {
                "at_sec": truth_at,
                "value": value,
                "event_id": str(event.get("event_id", "")),
            }
        )
        window_sec = aggregation.get("window_sec")
        if window_sec is not None:
            cutoff = truth_at - int(window_sec)
            samples[:] = [
                sample for sample in samples if int(sample["at_sec"]) >= cutoff
            ]
        values = [
            float(sample["value"])
            for sample in samples
            if sample.get("value") is not None
        ]
        if kind == "count":
            result: int | float = len(samples)
        elif kind == "sum":
            result = sum(values)
        elif kind == "average":
            result = sum(values) / len(values)
        elif kind == "minimum":
            result = min(values)
        else:
            result = max(values)
        metadata = deepcopy(projected["_binding"])
        metadata["source_event_ids"] = [sample["event_id"] for sample in samples]
        return (
            {
                binding.target_view_key: {
                    "aggregation": kind,
                    "value": result,
                    "sample_count": len(samples),
                    "window_sec": window_sec,
                    "group": {
                        path: value for path, value in zip(group_paths, group_values)
                    },
                },
                "_binding": metadata,
            },
            cache_key,
        )

    @staticmethod
    def _visible(
        event: dict[str, Any],
        route: ActorEventRoute,
    ) -> bool:
        """Match persisted contract audience; never infer scope from payload."""
        audience = event.get("audience")
        if not isinstance(audience, dict):
            return False
        dimensions = (
            ("subject_refs", route.subject_refs),
            ("area_refs", route.area_refs),
            ("jurisdiction_refs", route.jurisdiction_refs),
            ("organization_refs", route.organization_refs),
            ("institution_refs", route.institution_refs),
            ("route_refs", route.route_refs),
        )
        constrained = False
        comparable = False
        for name, expected_values in dimensions:
            expected = set(expected_values)
            if not expected:
                continue
            constrained = True
            actual = set(str(item) for item in audience.get(name, ()))
            if not actual:
                continue
            comparable = True
            if not expected & actual:
                return False
        if route.resource_patterns:
            constrained = True
            resources = tuple(str(item) for item in audience.get("resource_refs", ()))
            if resources:
                comparable = True
                if not any(
                    fnmatchcase(resource, pattern)
                    for resource in resources
                    for pattern in route.resource_patterns
                ):
                    return False
        if constrained:
            return comparable
        return route.allow_public and bool(audience.get("public", False))

    def next_due_sec(self) -> int | None:
        return min((row.due_sec for row in self._pending), default=None)

    def deliver_due(self, now_sec: int) -> list[ObservationRecord]:
        due = sorted(
            (row for row in self._pending if row.due_sec <= now_sec),
            key=lambda row: (row.due_sec, row.record.observation_id),
        )
        if not due:
            return []
        due_ids = {id(row) for row in due}
        self._pending = [row for row in self._pending if id(row) not in due_ids]
        delivered: list[ObservationRecord] = []
        for pending in due:
            record = pending.record
            if pending.sink == "query_cache":
                self._cache[pending.cache_key] = deepcopy(record)
            elif pending.sink == "actor_inbox":
                self._inboxes.setdefault(record.consumer_id, []).append(
                    deepcopy(record)
                )
            else:
                raise ValueError(f"unsupported projection sink: {pending.sink!r}")
            delivered.append(deepcopy(record))
        return delivered

    def inbox(
        self, consumer_id: str, *, include_stale: bool = True
    ) -> list[dict[str, Any]]:
        now = self.clock.seconds()
        rows = []
        for record in self._inboxes.get(consumer_id, []):
            record.stale = (
                record.expires_at_sec is not None and now >= record.expires_at_sec
            )
            if include_stale or not record.stale:
                rows.append(self._present(record))
        return rows

    def consume_inbox(self, consumer_id: str) -> list[dict[str, Any]]:
        rows = []
        for record in self._inboxes.get(consumer_id, []):
            if record.noticed:
                continue
            record.noticed = True
            self._beliefs.setdefault(record.actor_id, {})[record.observation_id] = (
                deepcopy(record)
            )
            rows.append(self._present(record, include_metadata=True))
        return rows

    def notice(self, actor_id: str, observation_id: str) -> bool:
        for rows in self._inboxes.values():
            for record in rows:
                if (
                    record.observation_id == observation_id
                    and record.actor_id == actor_id
                ):
                    record.noticed = True
                    self._beliefs.setdefault(actor_id, {})[observation_id] = deepcopy(
                        record
                    )
                    return True
        return False

    def forget(self, actor_id: str, *, older_than_sec: int) -> int:
        beliefs = self._beliefs.get(actor_id, {})
        removed = [
            key
            for key, value in beliefs.items()
            if value.delivered_at_sec < older_than_sec
        ]
        for key in removed:
            beliefs.pop(key, None)
        return len(removed)

    def beliefs(self, actor_id: str) -> list[dict[str, Any]]:
        return [self._present(row) for row in self._beliefs.get(actor_id, {}).values()]

    def snapshot(self) -> dict[str, Any]:
        return {
            "sequence": self._sequence,
            "cache": {key: asdict(value) for key, value in self._cache.items()},
            "pending": [
                {
                    "due_sec": row.due_sec,
                    "record": asdict(row.record),
                    "sink": row.sink,
                    "cache_key": row.cache_key,
                }
                for row in self._pending
            ],
            "inboxes": {
                key: [asdict(value) for value in rows]
                for key, rows in self._inboxes.items()
            },
            "beliefs": {
                key: {obs_id: asdict(value) for obs_id, value in rows.items()}
                for key, rows in self._beliefs.items()
            },
            "actor_routes": [asdict(value) for value in self._actor_routes],
            "bindings": [asdict(self._bindings[key]) for key in sorted(self._bindings)],
            "binding_samples": deepcopy(self._binding_samples),
        }

    def restore(self, state: dict[str, Any]) -> None:
        if contains_engine_internal_projection_key(state):
            raise BindingCompileError(
                "projection snapshot contains engine-internal fields"
            )
        self._sequence = int(state.get("sequence", 0))
        self._cache = {
            key: ObservationRecord(**deepcopy(value))
            for key, value in state.get("cache", {}).items()
        }
        self._pending = [
            PendingProjection(
                int(row["due_sec"]),
                ObservationRecord(**deepcopy(row["record"])),
                str(row["sink"]),
                str(row["cache_key"]),
            )
            for row in state.get("pending", [])
        ]
        self._inboxes = {
            key: [ObservationRecord(**deepcopy(value)) for value in rows]
            for key, rows in state.get("inboxes", {}).items()
        }
        self._beliefs = {
            key: {
                obs_id: ObservationRecord(**deepcopy(value))
                for obs_id, value in rows.items()
            }
            for key, rows in state.get("beliefs", {}).items()
        }
        self._actor_routes = [
            ActorEventRoute(**deepcopy(value))
            for value in state.get("actor_routes", [])
        ]

        self._bindings = {}
        for value in state.get("bindings", []):
            row = deepcopy(value)
            row["sources"] = tuple(
                SignalSource(
                    source_systems=tuple(source["source_systems"]),
                    event_types=tuple(source["event_types"]),
                    event_categories=tuple(source["event_categories"]),
                    payload_schema_ids=tuple(source["payload_schema_ids"]),
                )
                for source in row.get("sources", [])
            )
            row["scope"] = {
                name: tuple(values) for name, values in row.get("scope", {}).items()
            }
            row["predicates"] = tuple(row.get("predicates", ()))
            row["field_allowlist"] = tuple(row.get("field_allowlist", ()))
            row["field_denylist"] = tuple(row.get("field_denylist", ()))
            binding = CompiledSignalBinding(**row)
            self._bindings[binding.binding_id] = binding
        self._binding_samples = deepcopy(state.get("binding_samples", {}))

    def _record(
        self,
        consumer_id: str,
        actor_id: str,
        topic: str,
        source_id: str,
        payload: dict[str, Any],
        truth_at_sec: int,
        delivered_at_sec: int,
        ttl_sec: int,
        authority: float,
        confidence: float,
        *,
        truth_revision: int | None = None,
    ) -> ObservationRecord:
        if topic in ENGINE_INTERNAL_PROJECTION_KEYS:
            raise BindingCompileError(
                "observation topic cannot name an engine-internal field"
            )
        observation_id = f"obs-{self._sequence}"
        self._sequence += 1
        return ObservationRecord(
            observation_id,
            consumer_id,
            actor_id,
            topic,
            source_id,
            strip_engine_internal_projection(payload),
            truth_at_sec,
            self.clock.seconds(),
            delivered_at_sec,
            delivered_at_sec + ttl_sec if ttl_sec else None,
            authority,
            confidence,
            truth_revision,
        )

    @staticmethod
    def _cache_key(
        consumer_id: str,
        actor_id: str,
        capability: str,
        payload: dict[str, Any],
        resource_ref: str,
        policy: ProjectionPolicy,
    ) -> str:
        raw = json.dumps(
            [consumer_id, actor_id, capability, payload, resource_ref, asdict(policy)],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode()).hexdigest()

    @staticmethod
    def _shape(value: dict[str, Any], policy: ProjectionPolicy) -> dict[str, Any]:
        result = deepcopy(value)
        if policy.allowed_fields:
            result = {
                key: val for key, val in result.items() if key in policy.allowed_fields
            }
        for field_name in policy.denied_fields:
            result.pop(field_name, None)
        if policy.max_results is not None:
            for key, val in list(result.items()):
                if isinstance(val, list):
                    result[key] = val[: policy.max_results]
        return result

    @staticmethod
    def _present(
        record: ObservationRecord, *, include_metadata: bool = True
    ) -> dict[str, Any]:
        result = strip_engine_internal_projection(record.payload)
        if not include_metadata:
            return result
        result["_observation"] = {
            "observation_id": record.observation_id,
            "topic": record.topic,
            "source_id": record.source_id,
            "truth_at_sec": record.truth_at_sec,
            "published_at_sec": record.published_at_sec,
            "delivered_at_sec": record.delivered_at_sec,
            "expires_at_sec": record.expires_at_sec,
            "authority": record.authority,
            "confidence": record.confidence,
            "stale": record.stale,
        }
        return result
