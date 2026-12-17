"""Immutable events and canonical event type names for LifeWorld."""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any


ENGINE_VERSION = "lifeworld-v2.7"

CATEGORY_WORLD = "world"
CATEGORY_SYSTEM = "system"
CATEGORY_USER = "user"
CATEGORY_NOISE = "noise"
EVENT_CATEGORIES = frozenset(
    {CATEGORY_WORLD, CATEGORY_SYSTEM, CATEGORY_USER, CATEGORY_NOISE}
)

AUDIENCE_CLASSIFICATIONS = (
    "public",
    "internal",
    "confidential",
    "restricted",
)


@dataclass(frozen=True)
class EventAudience:
    """Explicit visibility metadata persisted with every projectable event."""

    classification: str = "restricted"
    public: bool = False
    subject_refs: tuple[str, ...] = ()
    area_refs: tuple[str, ...] = ()
    jurisdiction_refs: tuple[str, ...] = ()
    organization_refs: tuple[str, ...] = ()
    institution_refs: tuple[str, ...] = ()
    route_refs: tuple[str, ...] = ()
    resource_refs: tuple[str, ...] = ()
    purpose: str = "internal-control"

    def __post_init__(self) -> None:
        if self.classification not in AUDIENCE_CLASSIFICATIONS:
            raise ValueError(
                f"invalid audience classification: {self.classification!r}"
            )
        for name in (
            "subject_refs",
            "area_refs",
            "jurisdiction_refs",
            "organization_refs",
            "institution_refs",
            "route_refs",
            "resource_refs",
        ):
            values = tuple(
                dict.fromkeys(str(item) for item in getattr(self, name) if item)
            )
            object.__setattr__(self, name, values)


@dataclass(frozen=True)
class Event:
    """One immutable fact committed to the World Event Journal.

    EventContractRegistry assigns schema_id and, when the producer did not
    explicitly supply one, resolves EventAudience from the event's registered
    contract before the EventBus dispatches the event.
    """

    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = "unknown"
    category: str = CATEGORY_SYSTEM
    at_sec: int = 0
    datetime: str | None = None
    causal_chain_id: str | None = None
    parent_event_id: str | None = None
    event_id: str | None = None
    seq: int = -1
    engine_version: str = ENGINE_VERSION
    schema_id: str = ""
    audience: EventAudience | None = None
    aggregate_ref: str = ""
    aggregate_revision: int | None = None
    commit_id: str = ""
    commit_seq: int = -1
    causation_id: str = ""
    correlation_id: str = ""
    causal_graph_ref: str = ""
    causal_node_ref: str = ""
    root_causal_node_refs: tuple[str, ...] = ()
    parent_causal_node_refs: tuple[str, ...] = ()
    causal_correlation_refs: tuple[str, ...] = ()
    source_ref: str = ""
    causal_derivation: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not str(self.type).strip():
            raise ValueError("event type is required")
        if self.category not in EVENT_CATEGORIES:
            raise ValueError(f"invalid event category: {self.category!r}")
        if not isinstance(self.payload, dict):
            raise TypeError("event payload must be an object")
        try:
            json.dumps(self.payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("event payload must be JSON-serializable") from exc
        object.__setattr__(self, "payload", dict(self.payload))
        for field_name in (
            "root_causal_node_refs",
            "parent_causal_node_refs",
            "causal_correlation_refs",
        ):
            value = getattr(self, field_name)
            if isinstance(value, list):
                value = tuple(value)
                object.__setattr__(self, field_name, value)
            if not isinstance(value, tuple) or any(
                not isinstance(item, str) for item in value
            ):
                raise TypeError(f"{field_name} must be an array of strings")
        if self.causal_derivation is not None:
            if not isinstance(self.causal_derivation, dict):
                raise TypeError("causal_derivation must be an object or null")
            try:
                json.dumps(
                    self.causal_derivation,
                    ensure_ascii=False,
                    allow_nan=False,
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("causal_derivation must be JSON-serializable") from exc
            object.__setattr__(
                self,
                "causal_derivation",
                dict(self.causal_derivation),
            )
        if isinstance(self.audience, dict):
            object.__setattr__(self, "audience", EventAudience(**self.audience))
        elif self.audience is not None and not isinstance(self.audience, EventAudience):
            raise TypeError("event audience must be EventAudience or null")

    def with_meta(
        self,
        *,
        event_id: str,
        seq: int,
        at_sec: int,
        datetime: str,
        causal_chain_id: str,
        parent_event_id: str | None,
        commit_id: str = "",
        commit_seq: int = -1,
    ) -> "Event":
        return dataclasses.replace(
            self,
            event_id=event_id,
            seq=seq,
            at_sec=at_sec,
            datetime=datetime,
            causal_chain_id=causal_chain_id,
            parent_event_id=parent_event_id,
            commit_id=commit_id or self.commit_id,
            commit_seq=commit_seq if commit_seq >= 0 else self.commit_seq,
        )

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def causal_provenance(self) -> dict[str, Any] | None:
        """Project stable causal provenance, independent of event_id."""
        if not self.causal_node_ref:
            return None
        return {
            "causal_graph_ref": self.causal_graph_ref,
            "causal_node_ref": self.causal_node_ref,
            "root_causal_node_refs": list(self.root_causal_node_refs),
            "parent_causal_node_refs": list(self.parent_causal_node_refs),
            "causal_correlation_refs": list(self.causal_correlation_refs),
            "source_ref": self.source_ref,
        }


class WorldEvents:
    """Approved exogenous causes at the simulation boundary."""

    WEATHER_CHANGED = "WeatherChanged"
    AIR_QUALITY_CHANGED = "AirQualityChanged"
    SEASON_CHANGED = "SeasonChanged"
    POLICY_CHANGED = "PolicyChanged"
    HEALTH_PRESSURE_CHANGED = "HealthPressureChanged"
    LABOR_AVAILABILITY_CHANGED = "LaborAvailabilityChanged"
    COST_INDEX_CHANGED = "CostIndexChanged"
    SUPPLY_SHOCK = "SupplyShock"
    SUPPLY_RECOVERED = "SupplyRecovered"
    TRAFFIC_ACCIDENT = "TrafficAccident"
    CONSTRUCTION_STARTED = "ConstructionStarted"
    CONSTRUCTION_ENDED = "ConstructionEnded"
    INFRASTRUCTURE_DISRUPTED = "InfrastructureDisrupted"
    INFRASTRUCTURE_RESTORED = "InfrastructureRestored"
    HAZARD_OBSERVATION_RECORDED = "HazardObservationRecorded"
    POLICY_PUBLICATION_OBSERVED = "PolicyPublicationObserved"
    TRAFFIC_ACCIDENT_REPORTED = "TrafficAccidentReported"
    INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED = "InfrastructureRepairProgressObserved"
    NATURAL_HAZARD_STARTED = "NaturalHazardStarted"
    NATURAL_HAZARD_ENDED = "NaturalHazardEnded"


class SystemEvents:
    """Endogenous events emitted after canonical domain decisions."""

    REGIONAL_MOBILITY_CAPACITY_CHANGED = "RegionalMobilityCapacityChanged"
    REGIONAL_LOGISTICS_THROUGHPUT_CHANGED = "RegionalLogisticsThroughputChanged"
    REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED = (
        "RegionalWorkforceAttendancePressureChanged"
    )

    PRICE_CHANGED = "PriceChanged"

    STOCK_LOW = "StockLow"
    OUT_OF_STOCK = "OutOfStock"
    STOCK_RESTORED = "StockRestored"

    TRAFFIC_CHANGED = "TrafficChanged"

    DELIVERY_CREATED = "DeliveryCreated"
    DELIVERY_DELAYED = "DeliveryDelayed"

    POLICY_UPDATED = "PolicyUpdated"


class UserEvents:
    """User/agent requests or actions observed through realistic Apps."""
