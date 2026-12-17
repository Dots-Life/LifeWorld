"""Closed event contracts for LifeWorld's authoritative event boundary.

The registry is the single source of truth for causal admission, payload
schema identity, projectability, and audience extraction. Projection code never
guesses scope from arbitrary payload field names.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .async_contracts import ACTION_SCHEMA, INTERRUPT_SCHEMA
from .causality import (
    CAUSAL_ENVELOPE_ARRAY_FIELDS,
    CAUSAL_ENVELOPE_FIELDS,
    CausalContractError,
    causal_derivation_from_payload,
    causal_envelope_from_payload,
)
from .events import (
    CATEGORY_SYSTEM,
    CATEGORY_USER,
    CATEGORY_WORLD,
    ENGINE_VERSION,
    EVENT_CATEGORIES,
    Event,
    EventAudience,
    SystemEvents,
    UserEvents,
    WorldEvents,
)
from .package_events import PackageEventDelivery
from .producers import producer_system_for_source


class EventContractError(ValueError):
    """An event does not satisfy the registered public contract."""


CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY = "external-driver-only"
CAUSAL_ROLE_DERIVED_ONLY = "derived-only"
CAUSAL_ROLE_INTERNAL = "internal"
EVENT_CAUSAL_ROLES = frozenset(
    {
        CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY,
        CAUSAL_ROLE_DERIVED_ONLY,
        CAUSAL_ROLE_INTERNAL,
    }
)


_EVENT_TYPE_IDENTIFIER = re.compile(
    r"(?:[A-Z][A-Za-z0-9]*|[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+)"
)
_SYSTEM_IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")
_APP_PRODUCER_IDENTIFIER = re.compile(r"app:[A-Za-z0-9][A-Za-z0-9._-]*")
_COMMAND_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.-]*")
_SCHEMA_IDENTIFIER = re.compile(r"[a-z][a-z0-9.-]*")
_PAYLOAD_FIELD_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")


def _exact_event_type(value: Any, *, label: str) -> str:
    if type(value) is not str or not _EVENT_TYPE_IDENTIFIER.fullmatch(value):
        raise EventContractError(f"{label} must be an exact event identifier")
    return value


def _exact_system_identifier(value: Any, *, label: str, allow_app: bool = False) -> str:
    valid = type(value) is str and bool(_SYSTEM_IDENTIFIER.fullmatch(value))
    if allow_app:
        valid = valid or (
            type(value) is str and bool(_APP_PRODUCER_IDENTIFIER.fullmatch(value))
        )
    if not valid:
        raise EventContractError(f"{label} must be an exact system identifier")
    return value


def _canonical_string_tuple(
    value: Any,
    *,
    label: str,
    validator: Callable[[Any], str],
    allow_empty: bool,
) -> tuple[str, ...]:
    if type(value) is not tuple or (not allow_empty and not value):
        raise EventContractError(f"{label} must be an explicit tuple")
    for item in value:
        validator(item)
    if value != tuple(sorted(set(value))):
        raise EventContractError(f"{label} must be unique and canonically ordered")
    return value


PayloadValidator = Callable[[dict[str, Any]], None]


_TYPE_NAMES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
    "null": (type(None),),
}


@dataclass(frozen=True)
class PayloadSchema:
    schema_id: str
    required: tuple[str, ...] = ()
    properties: dict[str, tuple[str, ...]] = field(default_factory=dict)
    minimums: dict[str, float] = field(default_factory=dict)
    maximums: dict[str, float] = field(default_factory=dict)
    enums: dict[str, tuple[str, ...]] = field(default_factory=dict)
    nonempty: tuple[str, ...] = ()
    value_schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    allow_extra: bool = True
    validator: PayloadValidator | None = field(default=None, compare=False, repr=False)

    def __post_init__(self):
        from ..authoring.schema import validate_schema

        for name, schema in self.value_schemas.items():
            if name not in self.properties:
                raise EventContractError(
                    f"{self.schema_id}: nested field {name!r} is not declared"
                )
            validate_schema(schema, path=self.schema_id + "/" + name)

    def validate(self, payload: dict[str, Any]) -> None:
        if type(payload) is not dict:
            raise EventContractError(f"{self.schema_id}: payload must be an object")
        try:
            json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise EventContractError(
                f"{self.schema_id}: payload must be JSON-serializable"
            ) from exc
        missing = [name for name in self.required if name not in payload]
        if missing:
            raise EventContractError(
                f"{self.schema_id}: missing required fields: {', '.join(missing)}"
            )
        for name, allowed in self.properties.items():
            if name not in payload:
                continue
            value = payload[name]
            valid = any(type(value) in _TYPE_NAMES[type_name] for type_name in allowed)
            if not valid:
                raise EventContractError(
                    f"{self.schema_id}: field {name!r} must be {' or '.join(allowed)}"
                )
        for field_name, minimum in self.minimums.items():
            if (
                field_name in payload
                and payload[field_name] is not None
                and payload[field_name] < minimum
            ):
                raise EventContractError(
                    f"{self.schema_id}: field {field_name!r} must be >= {minimum}"
                )
        for field_name, maximum in self.maximums.items():
            if (
                field_name in payload
                and payload[field_name] is not None
                and payload[field_name] > maximum
            ):
                raise EventContractError(
                    f"{self.schema_id}: field {field_name!r} must be <= {maximum}"
                )
        if not self.allow_extra:
            extras = sorted(set(payload) - set(self.properties))
            if extras:
                raise EventContractError(
                    f"{self.schema_id}: unknown fields: {', '.join(extras)}"
                )
        for field_name, allowed in self.enums.items():
            if field_name in payload and payload[field_name] not in allowed:
                raise EventContractError(
                    f"{self.schema_id}: field {field_name!r} must be one of "
                    f"{list(allowed)}"
                )
        empty = [
            field_name
            for field_name in self.nonempty
            if not str(payload.get(field_name, "")).strip()
        ]
        if empty:
            raise EventContractError(
                f"{self.schema_id}: fields must be non-empty: {', '.join(empty)}"
            )
        from ..authoring.schema import AuthoringError, validate_value

        for name, schema in self.value_schemas.items():
            if name in payload:
                try:
                    validate_value(
                        payload[name], schema, path=self.schema_id + "/" + name
                    )
                except AuthoringError as exc:
                    raise EventContractError(str(exc)) from exc
        if self.validator is not None:
            self.validator(payload)


@dataclass(frozen=True)
class AudienceContract:
    classification: str = "confidential"
    public: bool = False
    subject_fields: tuple[str, ...] = ()
    area_fields: tuple[str, ...] = ()
    jurisdiction_fields: tuple[str, ...] = ()
    organization_fields: tuple[str, ...] = ()
    institution_fields: tuple[str, ...] = ()
    route_fields: tuple[str, ...] = ()
    resource_fields: tuple[str, ...] = ()
    purpose: str = "event-projection"

    @staticmethod
    def _values(payload: dict[str, Any], fields: Iterable[str]) -> tuple[str, ...]:
        result: list[str] = []
        for field_name in fields:
            value = payload.get(field_name)
            values = value if isinstance(value, (list, tuple, set)) else (value,)
            for item in values:
                if item is None:
                    continue
                text = str(item).strip()
                if text and text not in result:
                    result.append(text)
        return tuple(result)

    def resolve(self, payload: dict[str, Any]) -> EventAudience:
        return EventAudience(
            classification=self.classification,
            public=self.public,
            subject_refs=self._values(payload, self.subject_fields),
            area_refs=self._values(payload, self.area_fields),
            jurisdiction_refs=self._values(payload, self.jurisdiction_fields),
            organization_refs=self._values(payload, self.organization_fields),
            institution_refs=self._values(payload, self.institution_fields),
            route_refs=self._values(payload, self.route_fields),
            resource_refs=self._values(payload, self.resource_fields),
            purpose=self.purpose,
        )


@dataclass(frozen=True)
class EventContract:
    event_type: str
    payload_schema: PayloadSchema
    categories: tuple[str, ...]
    producer_systems: tuple[str, ...]
    consumer_systems: tuple[str, ...]
    causal_role: str
    projectable: bool
    audience: AudienceContract
    package_delivery: PackageEventDelivery | None = None

    @property
    def schema_id(self) -> str:
        return self.payload_schema.schema_id


class EventContractRegistry:
    """Register, validate, and normalize every event crossing the Kernel."""

    def __init__(self) -> None:
        self._contracts: dict[str, EventContract] = {}
        self._sealed_types: set[str] = set()
        self._extension_owners: set[str] = set()

    def register_extension_owner(self, owner: str) -> None:
        """Declare a package host without weakening canonical system checks."""
        owner = _exact_system_identifier(owner, label="extension owner")
        if owner in _EVENT_PROTOCOL_OWNER_SYSTEMS:
            raise EventContractError(
                f"extension cannot replace built-in owner: {owner}"
            )
        self._extension_owners.add(owner)

    def register(
        self, contract: EventContract, *, replace_existing: bool = False
    ) -> None:
        if type(contract) is not EventContract:
            raise EventContractError("contract must be an exact EventContract")
        if type(replace_existing) is not bool:
            raise EventContractError("replace_existing must be boolean")
        event_type = _exact_event_type(contract.event_type, label="event_type")
        if event_type in self._sealed_types:
            raise EventContractError(f"{event_type}: built-in event contract is sealed")

        if type(contract.categories) is not tuple:
            raise EventContractError(f"{event_type}: categories must be a tuple")
        if any(type(category) is not str for category in contract.categories):
            raise EventContractError(f"{event_type}: categories must contain strings")
        if contract.categories != tuple(sorted(set(contract.categories))):
            raise EventContractError(
                f"{event_type}: categories must be unique and canonically ordered"
            )
        if not contract.categories:
            raise EventContractError(f"{event_type}: at least one category is required")
        invalid_categories = sorted(set(contract.categories) - EVENT_CATEGORIES)
        if invalid_categories:
            raise EventContractError(
                f"{event_type}: invalid categories: {', '.join(invalid_categories)}"
            )
        schema = contract.payload_schema
        if type(schema) is not PayloadSchema:
            raise EventContractError(f"{event_type}: payload schema must be exact")
        if type(schema.schema_id) is not str or not _SCHEMA_IDENTIFIER.fullmatch(
            schema.schema_id
        ):
            raise EventContractError(
                f"{event_type}: payload schema_id must be an exact identifier"
            )
        if type(schema.required) is not tuple or any(
            type(field_name) is not str
            or not _PAYLOAD_FIELD_IDENTIFIER.fullmatch(field_name)
            for field_name in schema.required
        ):
            raise EventContractError(
                f"{event_type}: required must be an exact payload-field tuple"
            )
        if len(set(schema.required)) != len(schema.required):
            raise EventContractError(f"{event_type}: required fields must be unique")
        if type(schema.properties) is not dict:
            raise EventContractError(f"{event_type}: properties must be an exact dict")
        if type(schema.allow_extra) is not bool:
            raise EventContractError(f"{event_type}: allow_extra must be boolean")
        if type(schema.nonempty) is not tuple or any(
            type(field_name) is not str for field_name in schema.nonempty
        ):
            raise EventContractError(f"{event_type}: nonempty must be a string tuple")
        for label, constraints in (
            ("minimums", schema.minimums),
            ("maximums", schema.maximums),
            ("enums", schema.enums),
        ):
            if type(constraints) is not dict or any(
                type(field_name) is not str for field_name in constraints
            ):
                raise EventContractError(
                    f"{event_type}: {label} must be an exact string-keyed dict"
                )
        if any(type(values) is not tuple for values in schema.enums.values()):
            raise EventContractError(f"{event_type}: enums must contain tuples")
        if schema.validator is not None and not callable(schema.validator):
            raise EventContractError(f"{event_type}: payload validator is not callable")
        if not schema.properties:
            raise EventContractError(
                f"{event_type}: payload schema must declare at least one property"
            )
        missing_properties = sorted(set(schema.required) - set(schema.properties))
        if missing_properties:
            raise EventContractError(
                f"{event_type}: required fields lack property schemas: "
                + ", ".join(missing_properties)
            )
        for field_name, type_names in schema.properties.items():
            invalid_types = (
                sorted(set(type_names) - set(_TYPE_NAMES))
                if type(type_names) is tuple
                else ["non_tuple"]
            )
            if (
                type(field_name) is not str
                or not _PAYLOAD_FIELD_IDENTIFIER.fullmatch(field_name)
                or type(type_names) is not tuple
                or not type_names
                or any(type(type_name) is not str for type_name in type_names)
                or invalid_types
            ):
                raise EventContractError(
                    f"{event_type}: invalid payload property {field_name!r}"
                )
        unknown_enum_fields = sorted(set(schema.enums) - set(schema.properties))
        if unknown_enum_fields:
            raise EventContractError(
                f"{event_type}: enum constraints reference unknown fields: "
                + ", ".join(unknown_enum_fields)
            )
        empty_enums = sorted(
            field_name for field_name, values in schema.enums.items() if not values
        )
        if empty_enums:
            raise EventContractError(
                f"{event_type}: enum constraints cannot be empty: "
                + ", ".join(empty_enums)
            )
        unknown_nonempty = sorted(set(schema.nonempty) - set(schema.properties))
        if unknown_nonempty:
            raise EventContractError(
                f"{event_type}: nonempty constraints reference unknown fields: "
                + ", ".join(unknown_nonempty)
            )
        constrained_fields = set(schema.minimums) | set(schema.maximums)
        unknown_constraints = sorted(constrained_fields - set(schema.properties))
        if unknown_constraints:
            raise EventContractError(
                f"{event_type}: numeric constraints reference unknown fields: "
                + ", ".join(unknown_constraints)
            )
        invalid_ranges = sorted(
            field_name
            for field_name in set(schema.minimums) & set(schema.maximums)
            if schema.minimums[field_name] > schema.maximums[field_name]
        )
        if invalid_ranges:
            raise EventContractError(
                f"{event_type}: invalid numeric ranges: " + ", ".join(invalid_ranges)
            )
        for field_name in constrained_fields:
            allowed = set(schema.properties[field_name])
            if not allowed & {"integer", "number"}:
                raise EventContractError(
                    f"{event_type}: numeric constraint requires numeric field "
                    f"{field_name!r}"
                )
        for existing_type, existing in self._contracts.items():
            if existing_type != event_type and existing.schema_id == schema.schema_id:
                raise EventContractError(
                    f"{event_type}: schema_id {schema.schema_id!r} is already "
                    f"owned by {existing_type}"
                )
        producers = _canonical_string_tuple(
            contract.producer_systems,
            label=f"{event_type}: producer_systems",
            validator=lambda value: _exact_system_identifier(
                value,
                label=f"{event_type}: producer_system",
                allow_app=True,
            ),
            allow_empty=False,
        )
        consumers = _canonical_string_tuple(
            contract.consumer_systems,
            label=f"{event_type}: consumer_systems",
            validator=lambda value: _exact_system_identifier(
                value,
                label=f"{event_type}: consumer_system",
            ),
            allow_empty=True,
        )
        if (
            type(contract.causal_role) is not str
            or contract.causal_role not in EVENT_CAUSAL_ROLES
        ):
            raise EventContractError(
                f"{event_type}: causal_role must be one of {sorted(EVENT_CAUSAL_ROLES)}"
            )
        if type(contract.projectable) is not bool:
            raise EventContractError(f"{event_type}: projectable must be boolean")
        if type(contract.audience) is not AudienceContract:
            raise EventContractError(
                f"{event_type}: audience must be an exact AudienceContract"
            )
        if contract.package_delivery is not None:
            if type(contract.package_delivery) is not PackageEventDelivery:
                raise EventContractError(
                    "package_delivery requires an exact owner contract"
                )
            contract.package_delivery.validate(contract)
        if contract.causal_role == CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY:
            if contract.categories != (CATEGORY_WORLD,):
                raise EventContractError(
                    f"{event_type}: external-driver-only events must use only "
                    "the world category"
                )
            if not contract.projectable:
                raise EventContractError(
                    f"{event_type}: external-driver-only events must be projectable"
                )
            if producers != ("external-driver",):
                raise EventContractError(
                    f"{event_type}: external-driver-only events must be owned "
                    "only by external-driver"
                )
        if contract.projectable and schema.allow_extra:
            raise EventContractError(
                f"{event_type}: projectable events require a closed payload schema"
            )
        if event_type in self._contracts and not replace_existing:
            raise EventContractError(f"duplicate event contract: {event_type}")
        self._contracts[event_type] = replace(
            contract,
            event_type=event_type,
            producer_systems=producers,
            consumer_systems=consumers,
        )

    def register_internal(
        self,
        event_type: str,
        *,
        required: tuple[str, ...],
        properties: dict[str, tuple[str, ...]],
        categories: tuple[str, ...],
        producer_systems: tuple[str, ...],
        consumer_systems: tuple[str, ...],
        causal_role: str,
        projectable: bool,
        audience: AudienceContract,
        allow_extra: bool,
    ) -> None:
        """Register one explicit extension event; never infer it from emission."""
        self.register(
            EventContract(
                event_type,
                PayloadSchema(
                    _schema_id(event_type),
                    required=required,
                    properties=properties,
                    allow_extra=allow_extra,
                ),
                categories,
                producer_systems=producer_systems,
                consumer_systems=consumer_systems,
                causal_role=causal_role,
                projectable=projectable,
                audience=audience,
            )
        )

    def seal_existing(self) -> None:
        """Prevent extension packages from replacing canonical contracts."""
        self._sealed_types.update(self._contracts)

    def get(self, event_type: str) -> EventContract | None:
        return self._contracts.get(event_type)

    def require(self, event_type: str) -> EventContract:
        contract = self.get(event_type)
        if contract is None:
            raise EventContractError(f"unregistered event type: {event_type}")
        return contract

    def causal_role(self, event_type: str) -> str:
        return self.require(event_type).causal_role

    def is_external_driver_only(self, event_type: str) -> bool:
        contract = self.get(event_type)
        return bool(
            contract and contract.causal_role == CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY
        )

    def event_types_for_causal_role(self, causal_role: str) -> tuple[str, ...]:
        if causal_role not in EVENT_CAUSAL_ROLES:
            raise EventContractError(
                f"causal_role must be one of {sorted(EVENT_CAUSAL_ROLES)}"
            )
        return tuple(
            event_type
            for event_type, contract in sorted(self._contracts.items())
            if contract.causal_role == causal_role
        )

    def projectable_types(self) -> tuple[str, ...]:
        return tuple(
            event_type
            for event_type, contract in sorted(self._contracts.items())
            if contract.projectable
        )

    def normalize(
        self,
        event: Event,
        *,
        require_causal_role: str | None = None,
    ) -> Event:
        contract = self.get(event.type)
        if contract is None:
            raise EventContractError(f"unregistered event type: {event.type}")
        if (
            require_causal_role is not None
            and contract.causal_role != require_causal_role
        ):
            if require_causal_role not in EVENT_CAUSAL_ROLES:
                raise EventContractError(
                    f"required causal_role must be one of {sorted(EVENT_CAUSAL_ROLES)}"
                )
            raise EventContractError(
                f"{event.type}: causal_role is {contract.causal_role!r}, not "
                f"{require_causal_role!r}"
            )
        if event.category not in contract.categories:
            raise EventContractError(
                f"{event.type}: category {event.category!r} is not allowed; "
                f"expected one of {contract.categories}"
            )
        if event.engine_version != ENGINE_VERSION:
            raise EventContractError(
                f"{event.type}: engine_version must be {ENGINE_VERSION}"
            )
        try:
            producer_system = producer_system_for_source(event.source)
        except (TypeError, ValueError) as exc:
            raise EventContractError(
                f"{event.type}: invalid Event.source: {exc}"
            ) from exc
        if (
            contract.producer_systems
            and producer_system not in contract.producer_systems
        ):
            raise EventContractError(
                f"{event.type}: source {event.source!r} resolves to "
                f"unapproved producer {producer_system!r}; expected one of "
                f"{contract.producer_systems}"
            )
        if event.schema_id and event.schema_id != contract.schema_id:
            raise EventContractError(
                f"{event.type}: schema_id {event.schema_id!r} does not match "
                f"{contract.schema_id!r}"
            )
        contract.payload_schema.validate(event.payload)
        try:
            causal_envelope = causal_envelope_from_payload(event.payload)
        except CausalContractError as exc:
            raise EventContractError(f"{event.type}: {exc}") from exc
        causal_updates: dict[str, Any] = {}
        if causal_envelope is not None:
            for field_name, expected in causal_envelope.as_event_fields().items():
                supplied = getattr(event, field_name)
                if supplied and supplied != expected:
                    raise EventContractError(
                        f"{event.type}: event {field_name} does not match payload envelope"
                    )
                causal_updates[field_name] = expected
        try:
            causal_derivation = causal_derivation_from_payload(event.payload)
        except CausalContractError as exc:
            raise EventContractError(f"{event.type}: {exc}") from exc
        if causal_derivation is None:
            if event.causal_derivation is not None:
                raise EventContractError(
                    f"{event.type}: Event causal_derivation is absent from payload"
                )
        else:
            expected_derivation = causal_derivation.as_dict()
            if (
                event.causal_derivation is not None
                and event.causal_derivation != expected_derivation
            ):
                raise EventContractError(
                    f"{event.type}: Event causal_derivation does not match payload"
                )
            causal_updates["causal_derivation"] = expected_derivation
        audience = contract.audience.resolve(event.payload)
        if event.audience is not None and event.audience != audience:
            raise EventContractError(
                f"{event.type}: producer-supplied audience does not match "
                "the registered audience contract"
            )
        return replace(
            event,
            schema_id=contract.schema_id,
            audience=audience,
            **causal_updates,
        )

    def validate_assembly(
        self,
        *,
        system_names: tuple[str, ...],
        command_producers: dict[str, str],
        subscription_owners: dict[str, tuple[str, ...]],
    ) -> None:
        """Fail unless one canonical assembly realizes the static event protocols."""
        systems = _canonical_string_tuple(
            system_names,
            label="assembly system_names",
            validator=lambda value: _exact_system_identifier(
                value, label="assembly system_name"
            ),
            allow_empty=False,
        )
        runtime_systems = set(systems)
        infrastructure_owners = {
            "async",
            "external-driver",
            "regional-impact",
            "scheduler",
        }
        declared_runtime_systems = (
            set(_EVENT_PROTOCOL_OWNER_SYSTEMS) - infrastructure_owners
        )
        missing_systems = sorted(declared_runtime_systems - runtime_systems)
        undeclared_systems = sorted(
            runtime_systems - declared_runtime_systems - self._extension_owners
        )
        if missing_systems or undeclared_systems:
            raise EventContractError(
                "canonical event protocol system mismatch: "
                f"missing={missing_systems}, undeclared={undeclared_systems}"
            )

        if type(command_producers) is not dict:
            raise EventContractError("assembly command_producers must be an exact dict")
        for command_kind, producer_system in command_producers.items():
            if type(command_kind) is not str or not _COMMAND_IDENTIFIER.fullmatch(
                command_kind
            ):
                raise EventContractError(
                    "assembly command kind must be an exact identifier"
                )
            if type(producer_system) is not str:
                raise EventContractError(
                    f"{command_kind}: command producer must be an exact string"
                )
            if command_kind == "kernel.publish_event":
                if producer_system:
                    raise EventContractError(
                        "kernel.publish_event must preserve its admitted event source"
                    )
                continue
            _exact_system_identifier(
                producer_system, label=f"{command_kind}: command producer"
            )
            if producer_system not in runtime_systems | infrastructure_owners:
                raise EventContractError(
                    f"{command_kind}: undeclared command producer {producer_system!r}"
                )

        # Core lifecycle owners (such as the World async queue) can consume
        # facts as well as produce them. Their exact subscriptions below must
        # still match the static protocol; they are not domain System snapshots.
        consumer_owners = runtime_systems | infrastructure_owners
        if type(subscription_owners) is not dict:
            raise EventContractError(
                "assembly subscription_owners must be an exact dict"
            )
        typed_subscriptions: dict[str, tuple[str, ...]] = {}
        for event_type, owners in subscription_owners.items():
            if event_type != "*":
                _exact_event_type(event_type, label="subscription event_type")
                if event_type not in self._contracts:
                    raise EventContractError(
                        f"subscription references unregistered event: {event_type}"
                    )
            declared_owners = _canonical_string_tuple(
                owners,
                label=f"{event_type}: subscription owners",
                validator=lambda value, event_type=event_type: _exact_system_identifier(
                    value, label=f"{event_type}: subscription owner"
                ),
                allow_empty=True,
            )
            unknown_owners = sorted(set(declared_owners) - consumer_owners)
            if unknown_owners:
                raise EventContractError(
                    f"{event_type}: subscriptions have unknown owners: "
                    + ", ".join(unknown_owners)
                )
            if event_type != "*":
                typed_subscriptions[event_type] = declared_owners

        protocol_owners = set(_EVENT_PROTOCOL_OWNER_SYSTEMS) | self._extension_owners
        for contract in self.catalog():
            invalid_producers = sorted(set(contract.producer_systems) - protocol_owners)
            if invalid_producers:
                raise EventContractError(
                    f"{contract.event_type}: producers lack static protocols: "
                    + ", ".join(invalid_producers)
                )
            invalid_consumers = sorted(set(contract.consumer_systems) - consumer_owners)
            if invalid_consumers:
                raise EventContractError(
                    f"{contract.event_type}: consumers are not registered systems: "
                    + ", ".join(invalid_consumers)
                )
            actual_consumers = typed_subscriptions.get(contract.event_type, ())
            if actual_consumers != contract.consumer_systems:
                raise EventContractError(
                    f"{contract.event_type}: bound consumers {actual_consumers} "
                    f"do not match declared consumers {contract.consumer_systems}"
                )

    def catalog(self) -> tuple[EventContract, ...]:
        return tuple(self._contracts[name] for name in sorted(self._contracts))


def _schema_id(event_type: str) -> str:
    parts: list[str] = []
    token = ""
    for index, char in enumerate(event_type):
        if (
            char.isupper()
            and token
            and (
                not event_type[index - 1].isupper()
                or (index + 1 < len(event_type) and event_type[index + 1].islower())
            )
        ):
            parts.append(token.lower())
            token = char
        else:
            token += char
    if token:
        parts.append(token.lower())
    return "lifeworld.event." + "-".join(parts)


_COMMON_AUDIENCE = AudienceContract(
    classification="confidential",
    subject_fields=(
        "actor_ref",
        "actor_id",
        "user",
        "user_id",
        "owner_ref",
        "customer_ref",
        "patient_ref",
        "applicant_ref",
        "principal_ref",
        "holder_ref",
        "payer_ref",
        "payee_ref",
        "sender_ref",
        "recipient_ref",
        "target_ref",
        "audience_refs",
        "participant_refs",
        "party_refs",
    ),
    area_fields=(
        "area",
        "area_id",
        "areas",
        "nearby_areas",
        "origin",
        "destination",
        "from_area",
        "to_area",
    ),
    jurisdiction_fields=("jurisdiction", "jurisdiction_ref"),
    organization_fields=(
        "organization_ref",
        "organization_id",
        "provider_ref",
        "merchant_ref",
    ),
    institution_fields=("institution_ref", "institution_id"),
    route_fields=("route_ref", "route_refs"),
    resource_fields=(
        "resource_ref",
        "resource_id",
        "entity_id",
        "inventory_ref",
    ),
)

_PUBLIC_AREA_AUDIENCE = replace(
    _COMMON_AUDIENCE,
    classification="public",
    public=True,
    purpose="public-world-condition",
)

_PUBLIC_GLOBAL_AUDIENCE = AudienceContract(
    classification="public",
    public=True,
    purpose="public-world-condition",
)

_PUBLIC_POLICY_AUDIENCE = replace(
    _COMMON_AUDIENCE,
    classification="public",
    public=True,
    purpose="public-policy",
)

_INTERNAL_AUDIENCE = AudienceContract(
    classification="restricted",
    public=False,
    purpose="internal-control",
)


_BUILTIN_EVENT_TYPES = (
    "AssetConditionChanged",
    "AssetRegistered",
    "AsyncActionBlocked",
    "AsyncActionChanged",
    "AsyncActionDisrupted",
    "AsyncActionDisruptionRequested",
    "AsyncActionResolved",
    "AuthorityGranted",
    "AuthorityRevoked",
    "BackgroundInventoryConsumed",
    "CapacityReleased",
    "CapacityReserved",
    "CapacityResourceRegistered",
    "CatalogOfferAvailabilityChanged",
    "CatalogOfferRegistered",
    "CommitmentActivated",
    "CommitmentBreached",
    "CommitmentCancelled",
    "CommitmentCreated",
    "CommitmentObligationSatisfied",
    "CommitmentRemedied",
    "CommunicationMessageDelivered",
    "CommunicationMessageQueued",
    "CommunicationMessageRead",
    "CourierAssigned",
    "CourierMoved",
    "DeliveryCreated",
    "DeliveryDelayed",
    "DeliveryReadyForDispatch",
    "StockDispatched",
    "StockDispatchCancelled",
    "FulfillmentStatusChanged",
    "ETARevised",
    "EnvironmentConditionChanged",
    "IdentityCredentialIssued",
    "IdentityCredentialRevoked",
    "IdentitySubjectRegistered",
    "InformationObservationPublished",
    "InformationSourceRegistered",
    "InstitutionPolicyChanged",
    "InstitutionRegistered",
    "InstitutionRequestCompleted",
    "InstitutionRequestEscalated",
    "InstitutionRequestReviewRequired",
    "InstitutionRequestStarted",
    "InstitutionRequestSubmitted",
    "InstitutionWorkloadAdjusted",
    "InventoryRestocked",
    "MacroSignalUpdated",
    "MarketCellDefined",
    "MarketBackgroundPressureAdjusted",
    "MarketFrameCommitted",
    "MarketEffectSet",
    "MerchantAccepted",
    "MobilityEffectCleared",
    "NetworkEdgeConditionChanged",
    "NetworkFrameCommitted",
    "NetworkEdgeConnected",
    "NetworkLayerDefined",
    "NetworkNodeRegistered",
    "NetworkSignalDelivered",
    "NetworkSignalPropagated",
    "OrderDelivered",
    "OrderPickedUp",
    "OrderStatusChanged",
    "OrganizationProcessEventHandled",
    "OrganizationProcessTimerFired",
    "OrganizationProcessTransitioned",
    "OrganizationRegistered",
    "OutOfStock",
    "PolicyRegistered",
    "PolicyUpdated",
    "PreparationCompleted",
    "PriceChanged",
    "RelationshipEnded",
    "RelationshipRegistered",
    "ReputationReviewSubmitted",
    "ResourceAccountOpened",
    "ResourceDefined",
    "ResourceHeld",
    "ResourceHoldConsumed",
    "ResourceHoldReleased",
    "ResourceIssued",
    "ResourceRetired",
    "ResourceTransferred",
    "RiskIncidentOpened",
    "RiskIncidentResolved",
    "ScheduledCommandRejected",
    "ServiceVisitCompleted",
    "ServiceVisitDelayed",
    "ServiceVisitStarted",
    "SimulationProcessCommitted",
    "SpatialEntityLocated",
    "SpatialPlaceRegistered",
    "StockLow",
    "StockRestored",
    "SupplyQualityFailed",
    "SupplyWorkDelayed",
    "SupplyWorkOrderCreated",
    "SupplyWorkStageChanged",
    "TrafficChanged",
    "TrafficFrameCommitted",
    "JourneyStarted",
    "JourneyAdvanced",
    "JourneyCompleted",
    "JourneyCancelled",
    "WorkAssigned",
    "WorkReleased",
    "WorkerRegistered",
)

_USER_EVENT_TYPES = {
    value
    for name, value in vars(UserEvents).items()
    if name.isupper() and isinstance(value, str)
}

_NAMESPACED_EVENT_TYPES = {
    value
    for namespace in (WorldEvents, SystemEvents, UserEvents)
    for name, value in vars(namespace).items()
    if name.isupper() and isinstance(value, str)
}

_INTERNAL_EVENT_TYPES = {
    "ScheduledCommandRejected",
    "SimulationProcessCommitted",
}


# Internal schemas remain extensible because they are reducer-to-reducer
# protocols, but they are never blank: every canonical fact carries the stable
# identity needed to replay, deduplicate, and diagnose it. Any event promoted
# across the Projection boundary must replace this with a closed detailed
# schema below.
_MINIMAL_INTERNAL_REQUIRED: dict[str, tuple[str, ...]] = {
    "AssetConditionChanged": ("asset_id", "condition"),
    "AssetRegistered": ("asset_id",),
    "AuthorityGranted": ("grant_id", "principal_ref", "delegate_ref", "permission"),
    "AuthorityRevoked": ("grant_id",),
    "BackgroundInventoryConsumed": ("entity_id", "quantity"),
    "CapacityReleased": ("resource_id", "reservation_id"),
    "CapacityReserved": ("resource_id", "reservation_id", "quantity"),
    "CapacityResourceRegistered": ("resource_id",),
    "CatalogOfferAvailabilityChanged": ("offer_id", "available"),
    "CatalogOfferRegistered": ("offer_id", "provider_ref", "name", "category"),
    "CommitmentActivated": ("commitment_id", "accepted_by"),
    "CommitmentBreached": ("commitment_id", "obligation_id", "user"),
    "CommitmentCancelled": ("commitment_id",),
    "CommitmentCreated": ("commitment_id", "status", "accepted_by"),
    "CommitmentObligationSatisfied": ("commitment_id", "obligation_id"),
    "CommitmentRemedied": ("commitment_id", "obligation_id"),
    "CommunicationMessageQueued": (
        "message_id",
        "thread_id",
        "sender_ref",
        "recipient_ref",
        "body",
        "sender_operation",
    ),
    "CommunicationMessageRead": ("message_id", "reader_ref"),
    "CourierAssigned": ("order_id", "courier_id"),
    "CourierMoved": ("order_id", "courier_id", "place_id"),
    "DeliveryCreated": ("order_id", "eta_min", "user"),
    "DeliveryDelayed": ("order_id", "old_eta", "new_eta", "user"),
    "DeliveryReadyForDispatch": ("order_id",),
    "ETARevised": ("order_id", "old_eta", "new_eta"),
    "IdentityCredentialIssued": ("issuer_ref", "credential_id", "subject_id", "kind"),
    "IdentityCredentialRevoked": ("credential_id",),
    "IdentitySubjectRegistered": ("subject_id", "name"),
    "InformationObservationPublished": ("observation_id", "source_ref", "topic"),
    "InformationSourceRegistered": ("source_id", "name"),
    "InstitutionPolicyChanged": ("institution_id", "changes"),
    "InstitutionRegistered": ("institution_id", "name", "kind"),
    "InstitutionRequestCompleted": ("request_id", "result"),
    "InstitutionRequestEscalated": ("request_id", "reason"),
    "InstitutionRequestReviewRequired": ("request_id", "reason"),
    "InstitutionRequestStarted": ("request_id",),
    "InstitutionRequestSubmitted": (
        "request_id",
        "institution_id",
        "service_id",
        "requester_ref",
    ),
    "InstitutionWorkloadAdjusted": (
        "institution_id",
        "service_id",
        "arrivals",
        "completions",
    ),
    "InventoryRestocked": ("entity_id", "quantity"),
    "MacroSignalUpdated": ("factor", "value"),
    "MarketCellDefined": ("area", "category", "base_price"),
    "MarketBackgroundPressureAdjusted": ("area", "category", "demand", "supply"),
    "MarketEffectSet": (
        "effect_id",
        "area",
        "category",
        "demand_multiplier",
        "supply_multiplier",
        "half_life_sec",
    ),
    "MarketFrameCommitted": ("cells", "bucket_sec", "cause"),
    "MerchantAccepted": ("order_id", "prep_minutes"),
    "MobilityEffectCleared": ("area", "effect_id"),
    "JourneyStarted": ("journey_id", "entity_ref", "origin", "destination", "mode"),
    "JourneyAdvanced": (
        "journey_id",
        "entity_ref",
        "destination",
        "step_index",
        "progress",
    ),
    "JourneyCompleted": (
        "journey_id",
        "entity_ref",
        "destination",
        "step_index",
        "progress",
    ),
    "JourneyCancelled": ("journey_id", "entity_ref", "reason"),
    "TrafficFrameCommitted": ("link_loads", "bucket_sec", "cause"),
    "NetworkEdgeConditionChanged": ("edge_id", "changes"),
    "NetworkFrameCommitted": ("edges", "bucket_sec", "cause"),
    "NetworkEdgeConnected": ("edge_id", "layer_id", "origin_ref", "destination_ref"),
    "NetworkLayerDefined": ("layer_id", "kind"),
    "NetworkNodeRegistered": ("node_id",),
    "NetworkSignalDelivered": ("signal_id", "target_ref"),
    "NetworkSignalPropagated": (
        "signal_id",
        "layer_id",
        "origin_ref",
        "target_refs",
        "topic",
    ),
    "StockDispatched": (
        "order_id",
        "business_ref",
        "customer_ref",
        "merchant_ref",
        "origin",
        "destination",
        "mode",
        "items",
    ),
    "StockDispatchCancelled": (
        "order_id",
        "business_ref",
        "user",
        "merchant_ref",
        "reason",
    ),
    "FulfillmentStatusChanged": (
        "order_id",
        "business_ref",
        "user",
        "merchant_ref",
        "status",
        "at_sec",
    ),
    "OrderDelivered": ("order_id",),
    "OrderPickedUp": ("order_id",),
    "OrderStatusChanged": ("order_id", "status"),
    "OrganizationRegistered": ("organization_id", "name", "kind"),
    "OutOfStock": ("entity_id",),
    "PolicyRegistered": ("policy_id", "name", "kind"),
    "PreparationCompleted": ("order_id",),
    "RelationshipEnded": ("relationship_id",),
    "RelationshipRegistered": ("relationship_id", "subject_ref", "related_ref", "kind"),
    "ReputationReviewSubmitted": (
        "review_id",
        "entity_ref",
        "author_ref",
        "rating",
        "content",
    ),
    "ResourceAccountOpened": ("resource_id", "holder_ref", "balance"),
    "ResourceDefined": ("resource_id", "owner_ref", "kind", "unit"),
    "ResourceHeld": ("hold_id", "resource_id", "holder_ref", "amount"),
    "ResourceHoldConsumed": ("hold_id",),
    "ResourceHoldReleased": ("hold_id",),
    "ResourceIssued": ("resource_id", "holder_ref", "amount"),
    "ResourceRetired": ("resource_id", "holder_ref", "amount"),
    "ResourceTransferred": ("resource_id", "from_ref", "to_ref", "amount"),
    "RiskIncidentOpened": ("incident_id", "kind"),
    "RiskIncidentResolved": ("incident_id",),
    "ScheduledCommandRejected": (
        "schedule_id",
        "owner_system",
        "command_kind",
        "error_code",
        "message",
    ),
    "ServiceVisitCompleted": ("job_id",),
    "ServiceVisitDelayed": ("job_id", "delay_minutes"),
    "ServiceVisitStarted": ("job_id", "execution_revision"),
    "SimulationProcessCommitted": ("process_id", "tick", "at_sec"),
    "SpatialEntityLocated": ("entity_ref", "place_id"),
    "SpatialPlaceRegistered": ("place_id", "name", "kind"),
    "StockLow": ("entity_id", "available", "threshold"),
    "StockRestored": ("entity_id", "available", "threshold"),
    "SupplyQualityFailed": ("work_order_id", "rework_count"),
    "SupplyWorkDelayed": ("work_order_id", "stage", "reason"),
    "SupplyWorkOrderCreated": ("work_order_id",),
    "SupplyWorkStageChanged": ("work_order_id", "status"),
    "WorkAssigned": ("assignment_id", "worker_id"),
    "WorkReleased": ("assignment_id",),
    "WorkerRegistered": ("worker_id", "name"),
}

_OBJECT_FIELDS = frozenset(
    {
        "claim",
        "command",
        "existing",
        "new",
        "result",
        "visit",
        "changes",
        "link_loads",
        "cells",
        "edges",
    }
)
_ARRAY_FIELDS = frozenset({"categories", "offers", "target_refs", "accepted_by"})
_BOOLEAN_FIELDS = frozenset({"late"})
_NUMBER_FIELDS = frozenset(
    {
        "prep_minutes",
        "amount",
        "arrivals",
        "available",
        "balance",
        "base_occupancy",
        "demand_multiplier",
        "supply_multiplier",
        "half_life_sec",
        "base_price",
        "capacity",
        "completions",
        "copay",
        "covered",
        "delay_minutes",
        "demand",
        "end_sec",
        "eta_min",
        "fare",
        "new_eta",
        "old_eta",
        "price",
        "quantity",
        "rating",
        "rework_count",
        "start_sec",
        "supply",
        "tick",
        "at_sec",
        "value",
        "bucket_sec",
        "step_index",
        "progress",
    }
)


def _minimal_internal_schema(event_type: str) -> PayloadSchema:
    required = _MINIMAL_INTERNAL_REQUIRED.get(event_type, ())
    properties: dict[str, tuple[str, ...]] = {"metadata": ("object",)}
    for field_name in required:
        if field_name == "available":
            field_types = ("number", "boolean")
        elif field_name == "factor":
            field_types = ("string",)
        elif field_name in _OBJECT_FIELDS:
            field_types = ("object",)
        elif field_name in _ARRAY_FIELDS:
            field_types = ("array",)
        elif field_name in _BOOLEAN_FIELDS:
            field_types = ("boolean",)
        elif field_name in _NUMBER_FIELDS or field_name in {
            "version",
            "document_version",
        }:
            field_types = ("number",)
        else:
            field_types = ("string",)
        properties[field_name] = field_types
    if event_type in {
        "ServiceVisitStarted",
        "ServiceVisitDelayed",
        "ServiceVisitCompleted",
    }:
        properties.update(
            organization_ref=("string",), business_ref=("string",), user=("string",)
        )
    if event_type == "WorkAssigned":
        properties.update(
            organization_ref=("string",), task_ref=("string",), user=("string",)
        )
    if event_type == "ServiceVisitStarted":
        properties["execution_revision"] = ("integer",)
    if event_type in {"OutOfStock", "StockLow", "StockRestored"}:
        properties.update(
            area=("string",),
            category=("string",),
            available=("integer",),
            threshold=("integer",),
        )
    return PayloadSchema(
        _schema_id(event_type),
        required=required,
        properties=properties,
        minimums={"available": 0, "threshold": 0}
        if event_type in {"OutOfStock", "StockLow", "StockRestored"}
        else {},
        value_schemas={},
        allow_extra=True,
    )


_STATIC_INTERNAL_EVENT_SCHEMAS: dict[str, PayloadSchema] = {
    "AsyncActionChanged": PayloadSchema(
        _schema_id("AsyncActionChanged"),
        required=("action", "previous_revision", "operation"),
        properties={
            "action": ("object",),
            "previous_revision": ("integer",),
            "operation": ("string",),
        },
        value_schemas={"action": ACTION_SCHEMA},
        minimums={"previous_revision": 0},
        enums={"operation": ("submit", "respond", "cancel", "blocked", "resolve")},
        allow_extra=False,
    ),
    "AsyncActionDisruptionRequested": PayloadSchema(
        _schema_id("AsyncActionDisruptionRequested"),
        required=("ref", "interrupt", "cause", "entity_id"),
        properties={
            "ref": ("string",),
            "interrupt": ("object",),
            "cause": ("string",),
            "entity_id": ("string",),
        },
        value_schemas={"interrupt": INTERRUPT_SCHEMA},
        nonempty=("ref", "cause", "entity_id"),
        allow_extra=False,
    ),
    "AsyncActionDisrupted": PayloadSchema(
        _schema_id("AsyncActionDisrupted"),
        required=("ref", "kind", "cause", "entity_id"),
        properties={
            field: ("string",) for field in ("ref", "kind", "cause", "entity_id")
        },
        nonempty=("ref", "kind", "cause", "entity_id"),
        allow_extra=False,
    ),
    "OrganizationProcessEventHandled": PayloadSchema(
        _schema_id("OrganizationProcessEventHandled"),
        required=("trigger_id", "failures"),
        properties={"trigger_id": ("string",), "failures": ("array",)},
        nonempty=("trigger_id",),
        value_schemas={
            "failures": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        **{
                            field: {"type": "string", "minLength": 1}
                            for field in (
                                "organization_ref",
                                "process_id",
                                "instance_id",
                                "rule_id",
                                "trigger_id",
                                "error_code",
                            )
                        },
                        "at_sec": {"type": "integer", "minimum": 0},
                    },
                    "required": [
                        "organization_ref",
                        "process_id",
                        "instance_id",
                        "rule_id",
                        "trigger_id",
                        "error_code",
                        "at_sec",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        allow_extra=False,
    ),
    "OrganizationProcessTransitioned": PayloadSchema(
        _schema_id("OrganizationProcessTransitioned"),
        required=(
            "organization_ref",
            "process_id",
            "instance_id",
            "revision",
            "origin",
            "rule_id",
            "from_state",
            "to_state",
            "trigger_id",
        ),
        properties={
            "organization_ref": ("string",),
            "process_id": ("string",),
            "instance_id": ("string",),
            "revision": ("integer",),
            "origin": ("object",),
            "rule_id": ("string",),
            "from_state": ("string",),
            "to_state": ("string",),
            "trigger_id": ("string",),
        },
        allow_extra=False,
    ),
    "OrganizationProcessTimerFired": PayloadSchema(
        _schema_id("OrganizationProcessTimerFired"),
        required=(
            "organization_ref",
            "process_id",
            "instance_id",
            "revision",
            "origin",
            "timer_id",
            "expected_state",
        ),
        properties={
            "organization_ref": ("string",),
            "process_id": ("string",),
            "instance_id": ("string",),
            "revision": ("integer",),
            "origin": ("object",),
            "timer_id": ("string",),
            "expected_state": ("string",),
        },
        allow_extra=False,
    ),
}
_WORLD_EVENT_SCHEMAS: dict[str, PayloadSchema] = {
    WorldEvents.WEATHER_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.WEATHER_CHANGED),
        required=("area", "condition"),
        properties={
            "area": ("string",),
            "condition": ("string",),
            "temp_c": ("number", "null"),
            "source": ("string",),
            "process_id": ("string",),
            "duration_sec": ("integer",),
            "confidence": ("number",),
            "impact_scope": ("string",),
            "admin_level": ("string",),
            "impact_area_count": ("integer",),
        },
        minimums={"duration_sec": 0, "impact_area_count": 0},
        enums={
            "condition": ("clear", "rain", "storm", "heat", "snow", "fog", "wind"),
            "severity": ("normal", "low", "medium", "high", "critical"),
            "impact_scope": (
                "local",
                "community",
                "district",
                "city",
                "province",
                "national",
            ),
            "admin_level": (
                "local",
                "community",
                "district",
                "city",
                "province",
                "national",
            ),
        },
        nonempty=("area",),
    ),
    WorldEvents.AIR_QUALITY_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.AIR_QUALITY_CHANGED),
        required=("area", "aqi"),
        properties={
            "area": ("string",),
            "aqi": ("integer",),
            "pm25": ("number", "null"),
            "source": ("string",),
        },
        minimums={"aqi": 0, "pm25": 0},
        nonempty=("area",),
    ),
    WorldEvents.SEASON_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.SEASON_CHANGED),
        required=("area", "season"),
        properties={"area": ("string",), "season": ("string",)},
        nonempty=("area", "season"),
    ),
    WorldEvents.POLICY_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.POLICY_CHANGED),
        required=("kind", "name"),
        properties={
            "kind": ("string",),
            "name": ("string",),
            "data": ("object", "array", "string", "number", "boolean", "null"),
            "jurisdiction": ("string",),
            "policy_id": ("string",),
            "effective_from": ("string",),
            "effective_until": ("string",),
            "source_ref": ("string",),
            "source": ("string",),
            "source_name": ("string",),
            "reason": ("string",),
            "public": ("boolean",),
            "version": ("integer",),
            "new": ("object", "array", "string", "number", "boolean", "null"),
        },
        nonempty=("kind", "name"),
    ),
    WorldEvents.HEALTH_PRESSURE_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.HEALTH_PRESSURE_CHANGED),
        required=("area", "level"),
        properties={
            "area": ("string",),
            "level": ("string",),
            "kind": ("string",),
            "severity": ("string",),
        },
        nonempty=("area", "level"),
    ),
    WorldEvents.LABOR_AVAILABILITY_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.LABOR_AVAILABILITY_CHANGED),
        required=("area", "sector", "availability"),
        properties={
            "area": ("string",),
            "sector": ("string",),
            "availability": ("number",),
            "reason": ("string",),
        },
        minimums={"availability": 0},
        nonempty=("area", "sector"),
    ),
    WorldEvents.COST_INDEX_CHANGED: PayloadSchema(
        _schema_id(WorldEvents.COST_INDEX_CHANGED),
        required=("area", "index", "value"),
        properties={
            "area": ("string",),
            "index": ("string",),
            "value": ("number",),
            "previous": ("number", "null"),
        },
        minimums={"value": 0, "previous": 0},
        nonempty=("area", "index"),
    ),
    WorldEvents.SUPPLY_SHOCK: PayloadSchema(
        _schema_id(WorldEvents.SUPPLY_SHOCK),
        required=("category", "disruption_ref"),
        properties={
            "area": ("string",),
            "category": ("string",),
            "reason": ("string",),
            "severity": ("string",),
            "duration_days": ("integer",),
            "disruption_ref": ("string",),
        },
        minimums={"duration_days": 0},
        nonempty=("category", "disruption_ref"),
    ),
    WorldEvents.SUPPLY_RECOVERED: PayloadSchema(
        _schema_id(WorldEvents.SUPPLY_RECOVERED),
        required=("category", "disruption_ref"),
        properties={
            "area": ("string",),
            "category": ("string",),
            "disruption_ref": ("string",),
            "reason": ("string",),
        },
        nonempty=("category", "disruption_ref"),
    ),
    WorldEvents.TRAFFIC_ACCIDENT: PayloadSchema(
        _schema_id(WorldEvents.TRAFFIC_ACCIDENT),
        required=("area", "disruption_ref"),
        properties={
            "area": ("string",),
            "severity": ("string",),
            "duration_min": ("integer",),
            "disruption_ref": ("string",),
            "reason": ("string",),
        },
        minimums={"duration_min": 0},
        nonempty=("area", "disruption_ref"),
    ),
    WorldEvents.CONSTRUCTION_STARTED: PayloadSchema(
        _schema_id(WorldEvents.CONSTRUCTION_STARTED),
        required=("area", "disruption_ref"),
        properties={
            "area": ("string",),
            "duration_days": ("integer",),
            "disruption_ref": ("string",),
        },
        minimums={"duration_days": 0},
        nonempty=("area", "disruption_ref"),
    ),
    WorldEvents.CONSTRUCTION_ENDED: PayloadSchema(
        _schema_id(WorldEvents.CONSTRUCTION_ENDED),
        required=("area", "disruption_ref"),
        properties={"area": ("string",), "disruption_ref": ("string",)},
        nonempty=("area", "disruption_ref"),
    ),
    WorldEvents.INFRASTRUCTURE_DISRUPTED: PayloadSchema(
        _schema_id(WorldEvents.INFRASTRUCTURE_DISRUPTED),
        required=("area", "kind", "disruption_ref"),
        properties={
            "area": ("string",),
            "kind": ("string",),
            "disruption_ref": ("string",),
            "severity": ("string",),
            "duration_sec": ("integer",),
            "affects": ("array",),
        },
        minimums={"duration_sec": 0},
        nonempty=("area", "kind", "disruption_ref"),
    ),
    WorldEvents.INFRASTRUCTURE_RESTORED: PayloadSchema(
        _schema_id(WorldEvents.INFRASTRUCTURE_RESTORED),
        required=("area", "kind", "disruption_ref"),
        properties={
            "area": ("string",),
            "kind": ("string",),
            "disruption_ref": ("string",),
        },
        nonempty=("area", "kind", "disruption_ref"),
    ),
    WorldEvents.HAZARD_OBSERVATION_RECORDED: PayloadSchema(
        _schema_id(WorldEvents.HAZARD_OBSERVATION_RECORDED),
        required=(
            "area",
            "hazard_ref",
            "observation_ref",
            "hazard_kind",
            "observed_at",
            "wind_speed_mps",
            "rainfall_mm_per_hour",
            *CAUSAL_ENVELOPE_FIELDS,
        ),
        properties={
            "area": ("string",),
            "hazard_ref": ("string",),
            "observation_ref": ("string",),
            "hazard_kind": ("string",),
            "observed_at": ("string",),
            "wind_speed_mps": ("number",),
            "gust_speed_mps": ("number", "null"),
            "rainfall_mm_per_hour": ("number",),
            "pressure_hpa": ("number", "null"),
        },
        minimums={
            "wind_speed_mps": 0,
            "gust_speed_mps": 0,
            "rainfall_mm_per_hour": 0,
            "pressure_hpa": 0,
        },
        nonempty=(
            "area",
            "hazard_ref",
            "observation_ref",
            "hazard_kind",
            "observed_at",
        ),
    ),
    WorldEvents.POLICY_PUBLICATION_OBSERVED: PayloadSchema(
        _schema_id(WorldEvents.POLICY_PUBLICATION_OBSERVED),
        required=(
            "jurisdiction",
            "publication_ref",
            "policy_kind",
            "title",
            "published_at",
            *CAUSAL_ENVELOPE_FIELDS,
        ),
        properties={
            "jurisdiction": ("string",),
            "publication_ref": ("string",),
            "policy_kind": ("string",),
            "title": ("string",),
            "published_at": ("string",),
            "publisher": ("string",),
            "content_ref": ("string",),
            "announced_effective_from": ("string", "null"),
        },
        nonempty=(
            "jurisdiction",
            "publication_ref",
            "policy_kind",
            "title",
            "published_at",
        ),
    ),
    WorldEvents.TRAFFIC_ACCIDENT_REPORTED: PayloadSchema(
        _schema_id(WorldEvents.TRAFFIC_ACCIDENT_REPORTED),
        required=(
            "area",
            "report_ref",
            "reported_at",
            "severity",
            "location_ref",
            *CAUSAL_ENVELOPE_FIELDS,
        ),
        properties={
            "area": ("string",),
            "report_ref": ("string",),
            "reported_at": ("string",),
            "severity": ("string",),
            "location_ref": ("string",),
            "lane_blockage_ratio": ("number", "null"),
            "vehicles_involved": ("integer", "null"),
            "injuries_reported": ("integer", "null"),
        },
        minimums={
            "lane_blockage_ratio": 0,
            "vehicles_involved": 0,
            "injuries_reported": 0,
        },
        maximums={"lane_blockage_ratio": 1},
        nonempty=("area", "report_ref", "reported_at", "severity", "location_ref"),
    ),
    WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED: PayloadSchema(
        _schema_id(WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED),
        required=(
            "area",
            "observation_ref",
            "disruption_ref",
            "reported_at",
            "progress_ratio",
            "milestone",
            *CAUSAL_ENVELOPE_FIELDS,
        ),
        properties={
            "area": ("string",),
            "observation_ref": ("string",),
            "disruption_ref": ("string",),
            "reported_at": ("string",),
            "progress_ratio": ("number",),
            "milestone": ("string",),
            "crew_ref": ("string",),
            "note": ("string",),
        },
        minimums={"progress_ratio": 0},
        maximums={"progress_ratio": 1},
        enums={
            "milestone": (
                "assessed",
                "access_planning",
                "crew_dispatched",
                "debris_clearance_observed",
                "surface_work_observed",
                "inspection_observed",
                "access_restored",
            )
        },
        nonempty=(
            "area",
            "observation_ref",
            "disruption_ref",
            "reported_at",
            "milestone",
        ),
    ),
    WorldEvents.NATURAL_HAZARD_STARTED: PayloadSchema(
        _schema_id(WorldEvents.NATURAL_HAZARD_STARTED),
        required=("area", "kind", "hazard_ref"),
        properties={
            "area": ("string",),
            "kind": ("string",),
            "hazard_ref": ("string",),
            "severity": ("string",),
            "duration_sec": ("integer",),
            "affects": ("array",),
        },
        minimums={"duration_sec": 0},
        nonempty=("area", "kind", "hazard_ref"),
    ),
    WorldEvents.NATURAL_HAZARD_ENDED: PayloadSchema(
        _schema_id(WorldEvents.NATURAL_HAZARD_ENDED),
        required=("area", "kind", "hazard_ref"),
        properties={
            "area": ("string",),
            "kind": ("string",),
            "hazard_ref": ("string",),
        },
        nonempty=("area", "kind", "hazard_ref"),
    ),
}


@dataclass(frozen=True)
class DomainEventProtocol:
    """Closed produced/consumed event declaration for one runtime owner."""

    owner_system: str
    produces: tuple[str, ...]
    consumes: tuple[str, ...]

    def __post_init__(self) -> None:
        _exact_system_identifier(self.owner_system, label="event protocol owner")
        for label, values in (("produces", self.produces), ("consumes", self.consumes)):
            if type(values) is not tuple:
                raise EventContractError(
                    f"{self.owner_system}: event protocol {label} must be a tuple"
                )
            for event_type in values:
                _exact_event_type(
                    event_type,
                    label=f"{self.owner_system}: event protocol {label}",
                )
            if values != tuple(sorted(set(values))):
                raise EventContractError(
                    f"{self.owner_system}: event protocol {label} must be canonical"
                )


_DOMAIN_EVENT_PROTOCOLS = (
    DomainEventProtocol(
        "assets",
        produces=("AssetConditionChanged", "AssetRegistered"),
        consumes=("AssetConditionChanged", "AssetRegistered"),
    ),
    DomainEventProtocol(
        "async",
        produces=(
            "AsyncActionBlocked",
            "AsyncActionChanged",
            "AsyncActionDisrupted",
            "AsyncActionResolved",
        ),
        consumes=("AsyncActionChanged", "AsyncActionDisruptionRequested"),
    ),
    DomainEventProtocol(
        "authority",
        produces=("AuthorityGranted", "AuthorityRevoked"),
        consumes=("AuthorityGranted", "AuthorityRevoked"),
    ),
    DomainEventProtocol(
        "capacity",
        produces=(
            "CapacityReleased",
            "CapacityReserved",
            "CapacityResourceRegistered",
            "ResourceHeld",
            "ResourceHoldReleased",
        ),
        consumes=("CapacityReleased", "CapacityReserved", "CapacityResourceRegistered"),
    ),
    DomainEventProtocol(
        "catalog",
        produces=("CatalogOfferAvailabilityChanged", "CatalogOfferRegistered"),
        consumes=("CatalogOfferAvailabilityChanged", "CatalogOfferRegistered"),
    ),
    DomainEventProtocol(
        "commitments",
        produces=(
            "CommitmentActivated",
            "CommitmentBreached",
            "CommitmentCancelled",
            "CommitmentCreated",
            "CommitmentObligationSatisfied",
            "CommitmentRemedied",
        ),
        consumes=(
            "CommitmentActivated",
            "CommitmentBreached",
            "CommitmentCancelled",
            "CommitmentCreated",
            "CommitmentObligationSatisfied",
            "CommitmentRemedied",
        ),
    ),
    DomainEventProtocol(
        "communication",
        produces=(
            "CommunicationMessageDelivered",
            "CommunicationMessageQueued",
            "CommunicationMessageRead",
        ),
        consumes=(
            "AsyncActionBlocked",
            "AsyncActionResolved",
            "CommitmentBreached",
            "CommunicationMessageDelivered",
            "CommunicationMessageQueued",
            "CommunicationMessageRead",
            "DeliveryDelayed",
        ),
    ),
    DomainEventProtocol(
        "dispatch",
        produces=(
            "CourierAssigned",
            "CourierMoved",
            "DeliveryReadyForDispatch",
            "OrderDelivered",
            "OrderPickedUp",
            "OrderStatusChanged",
        ),
        consumes=(
            "CourierAssigned",
            "CourierMoved",
            "DeliveryReadyForDispatch",
            "OrderDelivered",
            "OrderPickedUp",
            "StockDispatchCancelled",
        ),
    ),
    DomainEventProtocol(
        "environment",
        produces=(
            "AirQualityChanged",
            "EnvironmentConditionChanged",
            "SeasonChanged",
            "WeatherChanged",
        ),
        consumes=(
            "AirQualityChanged",
            "HazardObservationRecorded",
            "SeasonChanged",
            "WeatherChanged",
        ),
    ),
    DomainEventProtocol(
        "external-driver",
        produces=(
            "HazardObservationRecorded",
            "InfrastructureRepairProgressObserved",
            "PolicyPublicationObserved",
            "TrafficAccidentReported",
        ),
        consumes=(),
    ),
    DomainEventProtocol(
        "fulfillment",
        produces=(
            "CapacityReleased",
            "CapacityReserved",
            "DeliveryCreated",
            "DeliveryDelayed",
            "DeliveryReadyForDispatch",
            "ETARevised",
            "FulfillmentStatusChanged",
            "MerchantAccepted",
            "OrderStatusChanged",
            "PreparationCompleted",
            "StockDispatchCancelled",
            "StockDispatched",
        ),
        consumes=(
            "CourierAssigned",
            "CourierMoved",
            "MerchantAccepted",
            "OrderDelivered",
            "OrderPickedUp",
            "PreparationCompleted",
            "StockDispatchCancelled",
            "StockDispatched",
            "TrafficChanged",
        ),
    ),
    DomainEventProtocol("geography", produces=(), consumes=()),
    DomainEventProtocol(
        "identity",
        produces=(
            "IdentityCredentialIssued",
            "IdentityCredentialRevoked",
            "IdentitySubjectRegistered",
        ),
        consumes=(
            "IdentityCredentialIssued",
            "IdentityCredentialRevoked",
            "IdentitySubjectRegistered",
        ),
    ),
    DomainEventProtocol(
        "information",
        produces=("InformationObservationPublished", "InformationSourceRegistered"),
        consumes=(
            "InformationObservationPublished",
            "InformationSourceRegistered",
            "InfrastructureRepairProgressObserved",
            "PolicyPublicationObserved",
            "TrafficAccidentReported",
        ),
    ),
    DomainEventProtocol(
        "institutions",
        produces=(
            "CommitmentCreated",
            "CommitmentObligationSatisfied",
            "HealthPressureChanged",
            "InstitutionPolicyChanged",
            "InstitutionRegistered",
            "InstitutionRequestCompleted",
            "InstitutionRequestEscalated",
            "InstitutionRequestReviewRequired",
            "InstitutionRequestStarted",
            "InstitutionRequestSubmitted",
            "InstitutionWorkloadAdjusted",
        ),
        consumes=(
            "InstitutionPolicyChanged",
            "InstitutionRegistered",
            "InstitutionRequestCompleted",
            "InstitutionRequestEscalated",
            "InstitutionRequestReviewRequired",
            "InstitutionRequestStarted",
            "InstitutionRequestSubmitted",
            "InstitutionWorkloadAdjusted",
        ),
    ),
    DomainEventProtocol(
        "inventory",
        produces=(
            "BackgroundInventoryConsumed",
            "InventoryRestocked",
            "OutOfStock",
            "StockLow",
            "StockRestored",
            "SupplyRecovered",
            "SupplyShock",
        ),
        consumes=(
            "BackgroundInventoryConsumed",
            "InventoryRestocked",
            "RiskIncidentResolved",
            "StockDispatchCancelled",
            "StockDispatched",
            "SupplyRecovered",
            "SupplyShock",
            "SupplyWorkOrderCreated",
        ),
    ),
    DomainEventProtocol(
        "market",
        produces=(
            "CostIndexChanged",
            "MarketBackgroundPressureAdjusted",
            "MarketCellDefined",
            "MarketEffectSet",
            "MarketFrameCommitted",
            "PriceChanged",
        ),
        consumes=(
            "EnvironmentConditionChanged",
            "MarketBackgroundPressureAdjusted",
            "MarketCellDefined",
            "MarketEffectSet",
            "MarketFrameCommitted",
            "OutOfStock",
            "StockLow",
            "StockRestored",
        ),
    ),
    DomainEventProtocol(
        "mobility",
        produces=(
            "ConstructionEnded",
            "ConstructionStarted",
            "InfrastructureDisrupted",
            "InfrastructureRestored",
            "JourneyAdvanced",
            "JourneyCancelled",
            "JourneyCompleted",
            "JourneyStarted",
            "MobilityEffectCleared",
            "TrafficChanged",
        ),
        consumes=(
            "ConstructionEnded",
            "ConstructionStarted",
            "EnvironmentConditionChanged",
            "InfrastructureDisrupted",
            "InfrastructureRepairProgressObserved",
            "InfrastructureRestored",
            "JourneyAdvanced",
            "JourneyCancelled",
            "JourneyCompleted",
            "JourneyStarted",
            "MobilityEffectCleared",
            "NaturalHazardEnded",
            "NaturalHazardStarted",
            "TrafficAccident",
            "TrafficAccidentReported",
        ),
    ),
    DomainEventProtocol(
        "networks",
        produces=(
            "NetworkEdgeConditionChanged",
            "NetworkEdgeConnected",
            "NetworkFrameCommitted",
            "NetworkLayerDefined",
            "NetworkNodeRegistered",
            "NetworkSignalDelivered",
            "NetworkSignalPropagated",
        ),
        consumes=(
            "NetworkEdgeConditionChanged",
            "NetworkEdgeConnected",
            "NetworkFrameCommitted",
            "NetworkLayerDefined",
            "NetworkNodeRegistered",
            "NetworkSignalDelivered",
            "RelationshipEnded",
            "RelationshipRegistered",
            "TrafficFrameCommitted",
        ),
    ),
    DomainEventProtocol(
        "organization_processes",
        produces=(
            "OrganizationProcessEventHandled",
            "OrganizationProcessTimerFired",
            "OrganizationProcessTransitioned",
        ),
        consumes=("OrganizationProcessEventHandled", "OrganizationProcessTransitioned"),
    ),
    DomainEventProtocol(
        "organizations",
        produces=("LaborAvailabilityChanged", "OrganizationRegistered"),
        consumes=("OrganizationRegistered",),
    ),
    DomainEventProtocol(
        "policy",
        produces=("PolicyChanged", "PolicyRegistered", "PolicyUpdated"),
        consumes=("PolicyChanged", "PolicyRegistered"),
    ),
    DomainEventProtocol(
        "regional-impact",
        produces=(
            "RegionalLogisticsThroughputChanged",
            "RegionalMobilityCapacityChanged",
            "RegionalWorkforceAttendancePressureChanged",
        ),
        consumes=(),
    ),
    DomainEventProtocol(
        "relationships",
        produces=("RelationshipEnded", "RelationshipRegistered"),
        consumes=("RelationshipEnded", "RelationshipRegistered"),
    ),
    DomainEventProtocol(
        "reputation",
        produces=("ReputationReviewSubmitted",),
        consumes=("ReputationReviewSubmitted",),
    ),
    DomainEventProtocol(
        "resources",
        produces=(
            "ResourceAccountOpened",
            "ResourceDefined",
            "ResourceHeld",
            "ResourceHoldConsumed",
            "ResourceHoldReleased",
            "ResourceIssued",
            "ResourceRetired",
            "ResourceTransferred",
        ),
        consumes=(
            "ResourceAccountOpened",
            "ResourceDefined",
            "ResourceHeld",
            "ResourceHoldConsumed",
            "ResourceHoldReleased",
            "ResourceIssued",
            "ResourceRetired",
            "ResourceTransferred",
        ),
    ),
    DomainEventProtocol(
        "risk",
        produces=(
            "AsyncActionDisruptionRequested",
            "NaturalHazardEnded",
            "NaturalHazardStarted",
            "RiskIncidentOpened",
            "RiskIncidentResolved",
            "TrafficAccident",
        ),
        consumes=(
            "AsyncActionDisrupted",
            "EnvironmentConditionChanged",
            "HealthPressureChanged",
            "InfrastructureDisrupted",
            "InfrastructureRestored",
            "NaturalHazardEnded",
            "NaturalHazardStarted",
            "OutOfStock",
            "PriceChanged",
            "RiskIncidentOpened",
            "RiskIncidentResolved",
            "SupplyRecovered",
            "SupplyShock",
            "TrafficAccident",
        ),
    ),
    DomainEventProtocol(
        "scheduler", produces=("ScheduledCommandRejected",), consumes=()
    ),
    DomainEventProtocol(
        "service_execution",
        produces=(
            "AssetConditionChanged",
            "ServiceVisitCompleted",
            "ServiceVisitDelayed",
            "ServiceVisitStarted",
            "WorkAssigned",
            "WorkReleased",
        ),
        consumes=(
            "ServiceVisitCompleted",
            "ServiceVisitDelayed",
            "ServiceVisitStarted",
        ),
    ),
    DomainEventProtocol(
        "simulation",
        produces=("MacroSignalUpdated", "SimulationProcessCommitted"),
        consumes=(
            "CostIndexChanged",
            "HazardObservationRecorded",
            "LaborAvailabilityChanged",
            "MacroSignalUpdated",
            "RegionalLogisticsThroughputChanged",
            "RegionalMobilityCapacityChanged",
            "RegionalWorkforceAttendancePressureChanged",
            "SimulationProcessCommitted",
        ),
    ),
    DomainEventProtocol(
        "spatial",
        produces=("SpatialEntityLocated", "SpatialPlaceRegistered"),
        consumes=("SpatialEntityLocated", "SpatialPlaceRegistered"),
    ),
    DomainEventProtocol(
        "supply_chain",
        produces=(
            "SupplyQualityFailed",
            "SupplyWorkDelayed",
            "SupplyWorkOrderCreated",
            "SupplyWorkStageChanged",
        ),
        consumes=(
            "SupplyWorkDelayed",
            "SupplyWorkOrderCreated",
            "SupplyWorkStageChanged",
        ),
    ),
    DomainEventProtocol("temporal", produces=(), consumes=()),
    DomainEventProtocol(
        "traffic",
        produces=("TrafficChanged", "TrafficFrameCommitted"),
        consumes=("TrafficFrameCommitted",),
    ),
    DomainEventProtocol("transit", produces=(), consumes=()),
    DomainEventProtocol(
        "workforce",
        produces=("WorkAssigned", "WorkReleased", "WorkerRegistered"),
        consumes=(
            "ServiceWorkRescheduled",
            "TrafficChanged",
            "WorkAssigned",
            "WorkReleased",
            "WorkerRegistered",
        ),
    ),
    DomainEventProtocol("world_data", produces=(), consumes=()),
)


from .city_events import (
    CITY_EVENTS,
    extend_protocols,
)

_BUILTIN_EVENT_TYPES = (*_BUILTIN_EVENT_TYPES, *CITY_EVENTS)
_DOMAIN_EVENT_PROTOCOLS = extend_protocols(_DOMAIN_EVENT_PROTOCOLS, DomainEventProtocol)
for _name, (_owner, _fields) in CITY_EVENTS.items():
    _STATIC_INTERNAL_EVENT_SCHEMAS[_name] = PayloadSchema(
        _schema_id(_name),
        required=tuple(_fields),
        properties={
            key: kind if isinstance(kind, tuple) else (kind,)
            for key, kind in _fields.items()
        },
        allow_extra=False,
    )


def _event_ownership_index(attribute: str) -> dict[str, tuple[str, ...]]:
    owners: dict[str, list[str]] = {}
    for protocol in _DOMAIN_EVENT_PROTOCOLS:
        for event_type in getattr(protocol, attribute):
            owners.setdefault(event_type, []).append(protocol.owner_system)
    return {
        event_type: tuple(sorted(event_owners))
        for event_type, event_owners in sorted(owners.items())
    }


_EVENT_PRODUCER_SYSTEMS = _event_ownership_index("produces")
_DECLARED_EVENT_CONSUMERS = _event_ownership_index("consumes")
_EVENT_CONSUMER_SYSTEMS = {
    event_type: _DECLARED_EVENT_CONSUMERS.get(event_type, ())
    for event_type in _EVENT_PRODUCER_SYSTEMS
}
_EVENT_PROTOCOL_OWNER_SYSTEMS = tuple(
    protocol.owner_system for protocol in _DOMAIN_EVENT_PROTOCOLS
)
if _EVENT_PROTOCOL_OWNER_SYSTEMS != tuple(sorted(set(_EVENT_PROTOCOL_OWNER_SYSTEMS))):
    raise EventContractError(
        "event protocol owners must be unique and canonically ordered"
    )


def build_builtin_event_registry() -> EventContractRegistry:
    registry = EventContractRegistry()
    world_event_types = set(_WORLD_EVENT_SCHEMAS)
    external_driver_types = {
        WorldEvents.HAZARD_OBSERVATION_RECORDED,
        WorldEvents.INFRASTRUCTURE_REPAIR_PROGRESS_OBSERVED,
        WorldEvents.POLICY_PUBLICATION_OBSERVED,
        WorldEvents.TRAFFIC_ACCIDENT_REPORTED,
    }
    builtins = set(_BUILTIN_EVENT_TYPES) | _NAMESPACED_EVENT_TYPES | world_event_types
    if set(_EVENT_PRODUCER_SYSTEMS) != builtins:
        raise EventContractError(
            "event producer declarations must cover current events exactly"
        )
    if set(_EVENT_CONSUMER_SYSTEMS) != builtins:
        raise EventContractError(
            "event consumer declarations must cover current events exactly"
        )
    undeclared_consumed_events = sorted(set(_DECLARED_EVENT_CONSUMERS) - builtins)
    if undeclared_consumed_events:
        raise EventContractError(
            "event consumer declarations reference unknown events: "
            + ", ".join(undeclared_consumed_events)
        )
    for event_type in sorted(builtins):
        if event_type in world_event_types:
            schema = _WORLD_EVENT_SCHEMAS[event_type]
            schema = replace(
                schema,
                properties={
                    "process_id": ("string",),
                    "source": ("string",),
                    "confidence": ("number",),
                    "severity": ("string",),
                    "reason": ("string",),
                    "public": ("boolean",),
                    "metadata": ("object",),
                    **{
                        field_name: ("array",)
                        if field_name in CAUSAL_ENVELOPE_ARRAY_FIELDS
                        else ("string",)
                        for field_name in CAUSAL_ENVELOPE_FIELDS
                    },
                    **schema.properties,
                },
                minimums={"confidence": 0.0, **schema.minimums},
                maximums={"confidence": 1.0, **schema.maximums},
                allow_extra=False,
            )
            external_driver_only = event_type in external_driver_types
            registry.register(
                EventContract(
                    event_type,
                    schema,
                    (CATEGORY_WORLD,),
                    producer_systems=_EVENT_PRODUCER_SYSTEMS[event_type],
                    consumer_systems=_EVENT_CONSUMER_SYSTEMS[event_type],
                    causal_role=CAUSAL_ROLE_EXTERNAL_DRIVER_ONLY
                    if external_driver_only
                    else CAUSAL_ROLE_DERIVED_ONLY,
                    projectable=True,
                    audience=_PUBLIC_POLICY_AUDIENCE
                    if event_type
                    in {
                        WorldEvents.POLICY_CHANGED,
                        WorldEvents.POLICY_PUBLICATION_OBSERVED,
                    }
                    else _PUBLIC_AREA_AUDIENCE,
                )
            )
            continue
        category = CATEGORY_USER if event_type in _USER_EVENT_TYPES else CATEGORY_SYSTEM
        internal = event_type in _INTERNAL_EVENT_TYPES
        registry.register(
            EventContract(
                event_type,
                _STATIC_INTERNAL_EVENT_SCHEMAS.get(
                    event_type, _minimal_internal_schema(event_type)
                ),
                (category,),
                producer_systems=_EVENT_PRODUCER_SYSTEMS[event_type],
                consumer_systems=_EVENT_CONSUMER_SYSTEMS[event_type],
                causal_role=CAUSAL_ROLE_INTERNAL,
                projectable=False,
                audience=AudienceContract(
                    classification="internal",
                    organization_fields=("organization_ref",),
                    purpose="organization-process-control",
                )
                if event_type in _STATIC_INTERNAL_EVENT_SCHEMAS
                else _INTERNAL_AUDIENCE
                if internal
                else _COMMON_AUDIENCE,
            )
        )
    regional_pressure_schemas = {
        SystemEvents.REGIONAL_MOBILITY_CAPACITY_CHANGED: "capacity_ratio",
        SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED: "throughput_ratio",
        SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED: "attendance_pressure_ratio",
    }
    for event_type, value_field in regional_pressure_schemas.items():
        current = registry.require(event_type)
        registry.register(
            replace(
                current,
                payload_schema=PayloadSchema(
                    _schema_id(event_type),
                    required=(
                        "area",
                        value_field,
                        "unit",
                        "profile_ref",
                        "driver_observation_refs",
                        "inputs",
                        "causal_derivation",
                        *CAUSAL_ENVELOPE_FIELDS,
                    ),
                    properties={
                        "area": ("string",),
                        value_field: ("number",),
                        "unit": ("string",),
                        "profile_ref": ("string",),
                        "driver_observation_refs": ("array",),
                        "inputs": ("object",),
                        "causal_derivation": ("object",),
                        **{
                            field_name: ("array",)
                            if field_name in CAUSAL_ENVELOPE_ARRAY_FIELDS
                            else ("string",)
                            for field_name in CAUSAL_ENVELOPE_FIELDS
                        },
                    },
                    minimums={value_field: 0},
                    maximums={value_field: 1},
                    enums={"unit": ("ratio",)},
                    nonempty=("area", "profile_ref", "driver_observation_refs"),
                    allow_extra=False,
                ),
                causal_role=CAUSAL_ROLE_DERIVED_ONLY,
                projectable=False,
                audience=_INTERNAL_AUDIENCE,
            ),
            replace_existing=True,
        )
    detailed: dict[str, tuple[tuple[str, ...], dict[str, tuple[str, ...]]]] = {
        "NotificationDelivered": (
            (
                "notification_id",
                "subject_ref",
                "issuer_ref",
                "at_sec",
                "title",
                "body",
                "kind",
                "reference_ref",
            ),
            {
                "notification_id": ("string",),
                "subject_ref": ("string",),
                "issuer_ref": ("string",),
                "at_sec": ("integer",),
                "title": ("string",),
                "body": ("string",),
                "kind": ("string",),
                "reference_ref": ("string",),
            },
        ),
        "JourneyCompleted": (
            ("journey_id", "entity_ref", "destination", "step_index", "progress"),
            {
                "journey_id": ("string",),
                "entity_ref": ("string",),
                "destination": ("string",),
                "step_index": ("integer",),
                "progress": ("number",),
            },
        ),
        "AsyncActionBlocked": (
            ("ref", "app_id", "description", "kind", "prompt"),
            {
                "ref": ("string",),
                "app_id": ("string",),
                "description": ("string",),
                "kind": ("string",),
                "prompt": ("string",),
                "notification_text": ("string",),
                "user": ("string", "null"),
            },
        ),
        "AsyncActionResolved": (
            ("ref", "app_id", "description", "result", "user", "notify_on_resolve"),
            {
                "ref": ("string",),
                "app_id": ("string",),
                "description": ("string",),
                "result": ("object",),
                "notify_on_resolve": ("boolean",),
                "notification_text": ("string",),
                "user": ("string", "null"),
            },
        ),
        "EnvironmentConditionChanged": (
            ("area", "condition", "dimension"),
            {
                "dimension": ("string",),
                "area": ("string",),
                "condition": ("string",),
                "previous": ("string",),
                "temperature_c": ("number", "null"),
                "aqi": ("integer",),
                "pm25": ("number", "null"),
                "season": ("string",),
            },
        ),
        "TrafficChanged": (
            ("area", "congestion"),
            {"area": ("string",), "congestion": ("number",), "cause": ("string",)},
        ),
        "PriceChanged": (
            ("area", "category", "old_price", "new_price"),
            {
                "area": ("string",),
                "category": ("string",),
                "old_price": ("number",),
                "new_price": ("number",),
                "entity_id": ("string",),
                "cause": ("string",),
            },
        ),
        "CommunicationMessageDelivered": (
            ("message_id", "sender_ref", "recipient_ref", "sender_operation"),
            {
                "message_id": ("string",),
                "sender_ref": ("string",),
                "sender_operation": ("string",),
                "recipient_ref": ("string",),
                "thread_id": ("string",),
                "subject": ("string",),
                "body": ("string",),
                "channel": ("string",),
            },
        ),
        SystemEvents.POLICY_UPDATED: (
            ("kind", "current"),
            {
                "kind": ("string",),
                "name": ("string",),
                "policy_id": ("string",),
                "jurisdiction": ("string",),
                "effective_from": ("string",),
                "effective_until": ("string",),
                "source_ref": ("string",),
                "source_name": ("string",),
                "version": ("integer",),
                "previous": ("object", "array", "string", "number", "boolean", "null"),
                "current": ("object", "array", "string", "number", "boolean", "null"),
                "source_event_id": ("string",),
            },
        ),
        "FulfillmentStatusChanged": (
            ("order_id", "business_ref", "user", "merchant_ref", "status", "at_sec"),
            {
                **{
                    name: ("string",)
                    for name in (
                        "order_id",
                        "business_ref",
                        "user",
                        "merchant_ref",
                        "status",
                    )
                },
                "at_sec": ("integer",),
            },
        ),
        "StockDispatched": (
            (
                "order_id",
                "business_ref",
                "customer_ref",
                "merchant_ref",
                "origin",
                "destination",
                "mode",
                "items",
            ),
            {
                **{
                    name: ("string",)
                    for name in (
                        "order_id",
                        "business_ref",
                        "customer_ref",
                        "merchant_ref",
                        "origin",
                        "destination",
                        "mode",
                    )
                },
                "items": ("array",),
            },
        ),
        "StockDispatchCancelled": (
            ("order_id", "business_ref", "user", "merchant_ref", "reason"),
            {
                name: ("string",)
                for name in (
                    "order_id",
                    "business_ref",
                    "user",
                    "merchant_ref",
                    "reason",
                )
            },
        ),
    }
    public_audiences = {
        "NotificationDelivered": AudienceContract(subject_fields=("subject_ref",)),
        "JourneyCompleted": AudienceContract(subject_fields=("entity_ref",)),
        "EnvironmentConditionChanged": _PUBLIC_AREA_AUDIENCE,
        "TrafficChanged": _PUBLIC_AREA_AUDIENCE,
        "PriceChanged": _PUBLIC_AREA_AUDIENCE,
        SystemEvents.POLICY_UPDATED: _PUBLIC_POLICY_AUDIENCE,
    }
    for event_type, (required, properties) in detailed.items():
        current = registry.require(event_type)
        registry.register(
            replace(
                current,
                payload_schema=PayloadSchema(
                    _schema_id(event_type),
                    required=required,
                    properties={"metadata": ("object",), **properties},
                    allow_extra=False,
                ),
                audience=public_audiences.get(event_type, current.audience),
                projectable=True,
            ),
            replace_existing=True,
        )
    from .package_events import install_builtin_package_deliveries

    install_builtin_package_deliveries(registry)
    untyped = [
        contract.event_type
        for contract in registry.catalog()
        if not contract.payload_schema.properties
    ]
    if untyped:
        raise EventContractError(
            "events missing payload schemas: " + ", ".join(untyped)
        )
    registry.seal_existing()
    return registry
