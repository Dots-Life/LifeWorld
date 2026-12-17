"""Authoritative business-record contracts registered by Domain Systems.

App Packages may reference these records for presentation, but cannot declare
owners, lifecycle states, canonical fields, or cross-record correlations. A
record owner is derived from the concrete System that registers the contract;
it is never trusted from App-authored metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Callable, Iterable, Protocol


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
_APP_IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]*")
_QUALIFIED = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_RESULT_PATH = re.compile(r"[a-z][a-z0-9_]*(?:\[\])?(?:\.[a-z][a-z0-9_]*)?")
_CARDINALITIES = frozenset({"one_to_one", "one_to_many", "many_to_one"})
_FIELD_KINDS = frozenset({"reference", "scalar", "typed_extension"})
_SCALAR_CONTRACTS = frozenset(
    {
        "scalar.boolean",
        "scalar.identifier",
        "scalar.integer",
        "scalar.number",
        "scalar.object",
        "scalar.state",
        "scalar.text",
    }
)
_REFERENCE_CONTRACT = "reference.record_id"


class BusinessTruthError(ValueError):
    """A System business-truth declaration or App reference is invalid."""


def _identifier(value: Any, *, label: str) -> str:
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise BusinessTruthError(f"{label} must be a canonical identifier")
    return value


def _app_identifier(value: Any, *, label: str) -> str:
    if type(value) is not str or not _APP_IDENTIFIER.fullmatch(value):
        raise BusinessTruthError(f"{label} must be a canonical App identifier")
    return value


def _qualified(value: Any, *, label: str) -> str:
    if type(value) is not str or not _QUALIFIED.fullmatch(value):
        raise BusinessTruthError(f"{label} must be a qualified identifier")
    return value


def _canonical_tuple(values: Any, *, label: str) -> tuple[str, ...]:
    if not isinstance(values, tuple) or not values:
        raise BusinessTruthError(f"{label} must be a non-empty tuple")
    for value in values:
        _identifier(value, label=label)
    if values != tuple(sorted(set(values))):
        raise BusinessTruthError(f"{label} must be unique and canonically ordered")
    return values


@dataclass(frozen=True)
class BusinessFieldContract:
    """Closed runtime type for one canonical business-record field."""

    name: str
    kind: str
    contract_id: str
    reference_record: str = ""
    optional: bool = False

    def __post_init__(self) -> None:
        _identifier(self.name, label="business field name")
        if type(self.kind) is not str or self.kind not in _FIELD_KINDS:
            raise BusinessTruthError("business field kind is invalid")
        _qualified(self.contract_id, label="business field contract_id")
        if type(self.optional) is not bool:
            raise BusinessTruthError("business field optional must be boolean")
        if self.kind == "scalar":
            if self.contract_id not in _SCALAR_CONTRACTS or self.reference_record:
                raise BusinessTruthError("business scalar field contract is invalid")
        elif self.kind == "reference":
            if self.contract_id != _REFERENCE_CONTRACT:
                raise BusinessTruthError("business reference field contract is invalid")
            _qualified(
                self.reference_record,
                label="business reference field target record",
            )
        elif self.reference_record:
            raise BusinessTruthError(
                "business typed-extension field cannot declare a reference record"
            )


def scalar_field(
    name: str, contract_id: str, *, optional: bool = False
) -> BusinessFieldContract:
    """Declare a field backed by one closed built-in scalar contract."""
    return BusinessFieldContract(name, "scalar", contract_id, optional=optional)


def reference_field(
    name: str, reference_record: str, *, optional: bool = False
) -> BusinessFieldContract:
    """Declare a typed reference to another canonical record identity."""
    return BusinessFieldContract(
        name,
        "reference",
        _REFERENCE_CONTRACT,
        reference_record=reference_record,
        optional=optional,
    )


def typed_extension_field(
    name: str, contract_id: str, *, optional: bool = False
) -> BusinessFieldContract:
    """Declare a leaf extension validated by an injected contract resolver."""
    return BusinessFieldContract(
        name, "typed_extension", contract_id, optional=optional
    )


def _validate_scalar(contract_id: str, value: Any) -> bool:
    if contract_id == "scalar.boolean":
        return type(value) is bool
    if contract_id == "scalar.identifier":
        return type(value) is str and bool(value) and value == value.strip()
    if contract_id == "scalar.integer":
        return type(value) is int
    if contract_id == "scalar.number":
        return type(value) in {int, float} and math.isfinite(value)
    if contract_id == "scalar.object":
        return type(value) is dict
    if contract_id in {"scalar.state", "scalar.text"}:
        return type(value) is str
    raise BusinessTruthError(f"unregistered scalar contract: {contract_id}")


ValueContractValidator = Callable[[Any], None]


@dataclass(frozen=True)
class BusinessProjection:
    """One owner query and its exact canonical record projection."""

    query: str
    result_path: str
    fields: tuple[str, ...]

    def __post_init__(self) -> None:
        _qualified(self.query, label="business projection query")
        if self.result_path != "$" and (
            type(self.result_path) is not str
            or not _RESULT_PATH.fullmatch(self.result_path)
        ):
            raise BusinessTruthError(
                "business projection result_path must be an exact record path"
            )
        _canonical_tuple(self.fields, label="business projection fields")

    @property
    def field_paths(self) -> tuple[tuple[str, str], ...]:
        prefix = "" if self.result_path == "$" else f"{self.result_path}."
        return tuple((field, f"{prefix}{field}") for field in self.fields)


@dataclass(frozen=True)
class BusinessLifecycleTrigger:
    """Closed external cause of one owner-applied lifecycle transition."""

    kind: str
    ref: str

    def __post_init__(self) -> None:
        if self.kind == "command":
            _qualified(self.ref, label="business lifecycle command trigger")
        elif self.kind == "event":
            if type(self.ref) is not str or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_.]*", self.ref
            ):
                raise BusinessTruthError(
                    "business lifecycle event trigger must be an exact event type"
                )
        else:
            raise BusinessTruthError(
                "business lifecycle trigger kind must be command or event"
            )


def command_trigger(ref: str) -> BusinessLifecycleTrigger:
    return BusinessLifecycleTrigger("command", ref)


def event_trigger(ref: str) -> BusinessLifecycleTrigger:
    return BusinessLifecycleTrigger("event", ref)


@dataclass(frozen=True)
class BusinessStateEffect:
    """One owner-applied creation, transition, or explicit reapply."""

    trigger: BusinessLifecycleTrigger
    source_state: str
    target_state: str
    idempotent_reapply: bool

    def __post_init__(self) -> None:
        if not isinstance(self.trigger, BusinessLifecycleTrigger):
            raise BusinessTruthError(
                "business state effect requires a typed lifecycle trigger"
            )
        if self.source_state:
            _identifier(self.source_state, label="business state effect source")
        _identifier(self.target_state, label="business state effect target")
        if type(self.idempotent_reapply) is not bool:
            raise BusinessTruthError(
                "business state effect idempotent_reapply must be boolean"
            )
        if (self.source_state == self.target_state) != self.idempotent_reapply:
            raise BusinessTruthError(
                "only same-state effects may be idempotent reapply effects"
            )


@dataclass(frozen=True)
class BusinessLifecycle:
    """Closed lifecycle backed by typed command or event triggers."""

    state_field: str
    states: tuple[str, ...]
    initial_states: tuple[str, ...]
    terminal_states: tuple[str, ...]
    effects: tuple[BusinessStateEffect, ...]

    def __post_init__(self) -> None:
        if not self.state_field:
            if any(
                (self.states, self.initial_states, self.terminal_states, self.effects)
            ):
                raise BusinessTruthError(
                    "stateless business lifecycle cannot declare state effects"
                )
            return
        _identifier(self.state_field, label="business lifecycle state_field")
        states = _canonical_tuple(self.states, label="business lifecycle states")
        if (
            not isinstance(self.initial_states, tuple)
            or not self.initial_states
            or tuple(sorted(set(self.initial_states))) != self.initial_states
            or set(self.initial_states) - set(states)
        ):
            raise BusinessTruthError("business lifecycle initial_states are invalid")
        if (
            not isinstance(self.terminal_states, tuple)
            or tuple(sorted(set(self.terminal_states))) != self.terminal_states
            or set(self.terminal_states) - set(states)
        ):
            raise BusinessTruthError("business lifecycle terminal_states are invalid")
        if not isinstance(self.effects, tuple) or not self.effects:
            raise BusinessTruthError("business lifecycle requires typed effects")
        keys = tuple(
            (
                effect.source_state,
                effect.target_state,
                effect.trigger.kind,
                effect.trigger.ref,
            )
            for effect in self.effects
        )
        if keys != tuple(sorted(set(keys))):
            raise BusinessTruthError(
                "business lifecycle effects must be unique and canonically ordered"
            )
        state_set = set(states)
        creations = set()
        adjacency: dict[str, set[str]] = {state: set() for state in states}
        for effect in self.effects:
            if effect.source_state and effect.source_state not in state_set:
                raise BusinessTruthError("business state effect has unknown source")
            if effect.target_state not in state_set:
                raise BusinessTruthError("business state effect has unknown target")
            if not effect.source_state:
                creations.add(effect.target_state)
            elif (
                effect.source_state in self.terminal_states
                and not effect.idempotent_reapply
            ):
                raise BusinessTruthError("terminal state cannot transition onward")
            elif not effect.idempotent_reapply:
                adjacency[effect.source_state].add(effect.target_state)
        if creations != set(self.initial_states):
            raise BusinessTruthError(
                "every initial state requires an exact creation effect"
            )
        for state in state_set - set(self.terminal_states):
            if not adjacency[state]:
                raise BusinessTruthError(
                    f"non-terminal business state has no outgoing transition: {state}"
                )
        reachable = set(self.initial_states)
        frontier = list(self.initial_states)
        while frontier:
            source = frontier.pop()
            for target in adjacency[source] - reachable:
                reachable.add(target)
                frontier.append(target)
        if reachable != state_set:
            raise BusinessTruthError(
                f"business lifecycle has unreachable states: {sorted(state_set - reachable)}"
            )


STATELESS_LIFECYCLE = BusinessLifecycle("", (), (), (), ())


@dataclass(frozen=True)
class BusinessRecordContract:
    """Canonical identity, typed fields, lifecycle, and owner-side projections."""

    record_type: str
    id_field: str
    field_contracts: tuple[BusinessFieldContract, ...]
    lifecycle: BusinessLifecycle
    projections: tuple[BusinessProjection, ...]

    def __post_init__(self) -> None:
        _qualified(self.record_type, label="business record_type")
        _identifier(self.id_field, label="business record id_field")
        if (
            not isinstance(self.field_contracts, tuple)
            or not self.field_contracts
            or any(
                not isinstance(field, BusinessFieldContract)
                for field in self.field_contracts
            )
        ):
            raise BusinessTruthError(
                "business record field_contracts must be a non-empty typed tuple"
            )
        fields = tuple(field.name for field in self.field_contracts)
        if fields != tuple(sorted(set(fields))):
            raise BusinessTruthError(
                "business record field_contracts must be unique and canonically ordered"
            )
        by_name = {field.name: field for field in self.field_contracts}
        identity = by_name.get(self.id_field)
        if (
            identity is None
            or identity.kind != "scalar"
            or identity.contract_id != "scalar.identifier"
            or identity.optional
        ):
            raise BusinessTruthError(
                "business record id_field must use required scalar.identifier"
            )
        if self.lifecycle.state_field:
            state = by_name.get(self.lifecycle.state_field)
            if (
                state is None
                or state.kind != "scalar"
                or state.contract_id != "scalar.state"
                or state.optional
            ):
                raise BusinessTruthError(
                    "business lifecycle state_field must use required scalar.state"
                )
        if not isinstance(self.projections, tuple) or not self.projections:
            raise BusinessTruthError(
                "business record requires an owner-side query projection"
            )
        if self.projections != tuple(
            sorted(self.projections, key=lambda item: (item.query, item.result_path))
        ):
            raise BusinessTruthError(
                "business record projections must be canonically ordered"
            )
        if any(projection.fields != fields for projection in self.projections):
            raise BusinessTruthError(
                "business projections must exactly expose canonical record fields"
            )

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(field.name for field in self.field_contracts)

    def field_contract(self, name: str) -> BusinessFieldContract:
        _identifier(name, label="business field lookup")
        try:
            return next(field for field in self.field_contracts if field.name == name)
        except StopIteration as exc:
            raise BusinessTruthError(
                f"{self.record_type}: unknown canonical field {name}"
            ) from exc


@dataclass(frozen=True)
class BusinessCorrelationContract:
    """Typed reference with closed lifecycle presence semantics."""

    correlation_type: str
    source_record: str
    source_field: str
    target_record: str
    target_field: str
    cardinality: str
    presence: str
    required_when_states: tuple[str, ...]

    def __post_init__(self) -> None:
        _qualified(self.correlation_type, label="business correlation_type")
        _qualified(self.source_record, label="business correlation source_record")
        _identifier(self.source_field, label="business correlation source_field")
        _qualified(self.target_record, label="business correlation target_record")
        _identifier(self.target_field, label="business correlation target_field")
        if self.cardinality not in _CARDINALITIES:
            raise BusinessTruthError("business correlation cardinality is invalid")
        if self.presence not in {"optional", "required_when_states"}:
            raise BusinessTruthError("business correlation presence is invalid")
        if self.presence == "optional":
            if self.required_when_states:
                raise BusinessTruthError(
                    "optional business correlation cannot require lifecycle states"
                )
        else:
            _canonical_tuple(
                self.required_when_states,
                label="business correlation required_when_states",
            )


class PresentationSource(Protocol):
    path: str


class PresentationBinding(Protocol):
    truth_ref: str
    source: PresentationSource
    field_bindings: tuple[tuple[str, str], ...]


class BusinessTruthRegistry:
    """World-owned registry assembled only from registered Domain Systems."""

    def __init__(self) -> None:
        self._records: dict[str, BusinessRecordContract] = {}
        self._owners: dict[str, str] = {}
        self._correlations: dict[str, BusinessCorrelationContract] = {}
        self._value_contracts: dict[str, ValueContractValidator] = {}

    def register_value_contract(
        self, contract_id: str, validator: ValueContractValidator
    ) -> None:
        """Register one consumer-owned typed-extension codec, without imports."""
        _qualified(contract_id, label="business value contract id")
        if contract_id in _SCALAR_CONTRACTS or contract_id == _REFERENCE_CONTRACT:
            raise BusinessTruthError(
                f"built-in business value contract cannot be replaced: {contract_id}"
            )
        if not callable(validator):
            raise BusinessTruthError(
                "business value contract validator is not callable"
            )
        if contract_id in self._value_contracts:
            raise BusinessTruthError(
                f"duplicate business value contract: {contract_id}"
            )
        self._value_contracts[contract_id] = validator

    @property
    def records(self) -> dict[str, BusinessRecordContract]:
        return dict(self._records)

    @property
    def correlations(self) -> dict[str, BusinessCorrelationContract]:
        return dict(self._correlations)

    def owner_ref(self, record_type: str) -> str:
        try:
            return f"domain:{self._owners[record_type]}"
        except KeyError as exc:
            raise BusinessTruthError(
                f"unknown business truth reference: {record_type}"
            ) from exc

    def require(self, record_type: str) -> BusinessRecordContract:
        try:
            return self._records[record_type]
        except KeyError as exc:
            raise BusinessTruthError(
                f"unknown business truth reference: {record_type}"
            ) from exc

    def register_system(
        self,
        system_name: str,
        records: Iterable[BusinessRecordContract],
        correlations: Iterable[BusinessCorrelationContract],
        *,
        query_producers: dict[str, str],
    ) -> None:
        """Register declarations after the concrete System installed its queries."""
        _identifier(system_name, label="business truth System name")
        record_rows = tuple(records)
        correlation_rows = tuple(correlations)
        staged_records: dict[str, BusinessRecordContract] = {}
        staged_owners: dict[str, str] = {}
        staged_correlations: dict[str, BusinessCorrelationContract] = {}
        for record in record_rows:
            if not isinstance(record, BusinessRecordContract):
                raise BusinessTruthError(
                    "System business records must be typed contracts"
                )
            if record.record_type.split(".", 1)[0] != system_name:
                raise BusinessTruthError(
                    f"{record.record_type}: namespace does not match System {system_name}"
                )
            if (
                record.record_type in self._records
                or record.record_type in staged_records
            ):
                raise BusinessTruthError(
                    f"duplicate business record registration: {record.record_type}"
                )
            foreign_queries = {
                projection.query: query_producers.get(projection.query)
                for projection in record.projections
                if query_producers.get(projection.query) != system_name
            }
            if foreign_queries:
                raise BusinessTruthError(
                    f"{record.record_type}: projection owner mismatch: {foreign_queries}"
                )
            staged_records[record.record_type] = record
            staged_owners[record.record_type] = system_name
        available_records = {**self._records, **staged_records}
        for correlation in correlation_rows:
            if correlation.source_record.split(".", 1)[0] != system_name:
                raise BusinessTruthError(
                    f"{correlation.correlation_type}: source owner mismatch"
                )
            if (
                correlation.correlation_type in self._correlations
                or correlation.correlation_type in staged_correlations
            ):
                raise BusinessTruthError(
                    f"duplicate business correlation: {correlation.correlation_type}"
                )
            source = available_records.get(correlation.source_record)
            if source is None or correlation.source_field not in source.fields:
                raise BusinessTruthError(
                    f"{correlation.correlation_type}: invalid source field"
                )
            staged_correlations[correlation.correlation_type] = correlation
        self._records.update(staged_records)
        self._owners.update(staged_owners)
        self._correlations.update(staged_correlations)

    def validate_complete(
        self,
        *,
        command_producers: dict[str, str],
        event_contracts: Any,
        event_subscribers: dict[str, tuple[str, ...]],
    ) -> None:
        """Validate cross-System evidence after canonical assembly completes."""
        for record_type, record in sorted(self._records.items()):
            unknown_extensions = {
                field.contract_id
                for field in record.field_contracts
                if field.kind == "typed_extension"
                and field.contract_id not in self._value_contracts
            }
            if unknown_extensions:
                raise BusinessTruthError(
                    f"{record_type}: unregistered typed field contracts: "
                    f"{sorted(unknown_extensions)}"
                )
            for field in record.field_contracts:
                if field.kind != "reference":
                    continue
                target = self.require(field.reference_record)
                identity = target.field_contract(target.id_field)
                if identity.contract_id != "scalar.identifier":
                    raise BusinessTruthError(
                        f"{record_type}.{field.name}: reference target has no typed ID"
                    )
            owner = self._owners[record_type]
            for effect in record.lifecycle.effects:
                trigger = effect.trigger
                if trigger.kind == "command":
                    producer = command_producers.get(trigger.ref)
                    if producer != owner:
                        raise BusinessTruthError(
                            f"{record_type}: command trigger {trigger.ref} is owned by "
                            f"{producer!r}, not {owner}"
                        )
                    continue
                get_contract = getattr(event_contracts, "get", None)
                if not callable(get_contract) or get_contract(trigger.ref) is None:
                    raise BusinessTruthError(
                        f"{record_type}: event trigger has no registered contract: "
                        f"{trigger.ref}"
                    )
                if owner not in event_subscribers.get(trigger.ref, ()):
                    raise BusinessTruthError(
                        f"{record_type}: owner {owner} is not subscribed to event "
                        f"trigger {trigger.ref}"
                    )
        for name, correlation in sorted(self._correlations.items()):
            source = self.require(correlation.source_record)
            target = self.require(correlation.target_record)
            if correlation.source_field not in source.fields:
                raise BusinessTruthError(
                    f"{name}: unknown source field {correlation.source_field}"
                )
            if correlation.target_field not in target.fields:
                raise BusinessTruthError(
                    f"{name}: unknown target field {correlation.target_field}"
                )
            source_field = source.field_contract(correlation.source_field)
            if (
                source_field.kind != "reference"
                or source_field.reference_record != correlation.target_record
                or not source_field.optional
            ):
                raise BusinessTruthError(
                    f"{name}: source field has no matching typed reference contract"
                )
            if correlation.target_field != target.id_field:
                raise BusinessTruthError(
                    f"{name}: correlation target must be canonical record identity"
                )
            if correlation.presence == "required_when_states" and (
                not source.lifecycle.state_field
                or set(correlation.required_when_states) - set(source.lifecycle.states)
            ):
                raise BusinessTruthError(
                    f"{name}: required correlation states are not in source lifecycle"
                )

    def _validate_field_value(
        self,
        record: BusinessRecordContract,
        field: BusinessFieldContract,
        value: Any,
    ) -> None:
        if value is None or (type(value) is str and not value):
            if field.optional:
                return
            raise BusinessTruthError(
                f"{record.record_type}.{field.name}: required value is empty"
            )
        if field.kind == "scalar":
            valid = _validate_scalar(field.contract_id, value)
        elif field.kind == "reference":
            valid = _validate_scalar("scalar.identifier", value)
        else:
            try:
                validator = self._value_contracts[field.contract_id]
            except KeyError as exc:
                raise BusinessTruthError(
                    f"{record.record_type}.{field.name}: unregistered value contract "
                    f"{field.contract_id}"
                ) from exc
            try:
                validator(value)
            except (TypeError, ValueError) as exc:
                raise BusinessTruthError(
                    f"{record.record_type}.{field.name}: value violates "
                    f"{field.contract_id}: {exc}"
                ) from exc
            return
        if not valid:
            raise BusinessTruthError(
                f"{record.record_type}.{field.name}: value violates {field.contract_id}"
            )
        if field.contract_id == "scalar.state" and value not in record.lifecycle.states:
            raise BusinessTruthError(
                f"{record.record_type}.{field.name}: unknown lifecycle state {value!r}"
            )

    def validate_projection_sample(
        self, record_type: str, query: str, result: dict[str, Any]
    ) -> tuple[str, ...]:
        """Extract stable IDs from one real owner-query result, failing closed."""
        record = self.require(record_type)
        projection = next(
            (item for item in record.projections if item.query == query), None
        )
        if projection is None:
            raise BusinessTruthError(
                f"{record_type}: query is not a declared owner projection: {query}"
            )
        if not isinstance(result, dict):
            raise BusinessTruthError(
                f"{record_type}: projection result is not an object"
            )
        if projection.result_path == "$":
            rows = [result]
        elif projection.result_path.endswith("[]"):
            root = projection.result_path.removesuffix("[]")
            value = result.get(root)
            if not isinstance(value, list) or not value:
                raise BusinessTruthError(
                    f"{record_type}: projection sample has no records at {root}"
                )
            rows = value
        else:
            value = result.get(projection.result_path)
            if not isinstance(value, dict):
                raise BusinessTruthError(
                    f"{record_type}: projection sample has no record at "
                    f"{projection.result_path}"
                )
            rows = [value]
        ids = []
        for row in rows:
            if not isinstance(row, dict):
                raise BusinessTruthError(
                    f"{record_type}: projection sample record is not an object"
                )
            missing = set(projection.fields) - set(row)
            if missing:
                raise BusinessTruthError(
                    f"{record_type}: projection sample omits fields: {sorted(missing)}"
                )
            for field in record.field_contracts:
                self._validate_field_value(record, field, row[field.name])
            for correlation in self._correlations.values():
                if (
                    correlation.source_record == record_type
                    and correlation.presence == "required_when_states"
                    and row[record.lifecycle.state_field]
                    in correlation.required_when_states
                    and not row[correlation.source_field]
                ):
                    raise BusinessTruthError(
                        f"{correlation.correlation_type}: required reference is empty"
                    )
            ids.append(row[record.id_field])
        if len(ids) != len(set(ids)):
            raise BusinessTruthError(
                f"{record_type}: projection sample has duplicate stable IDs"
            )
        return tuple(ids)

    def validate_presentations(
        self, app_id: str, bindings: Iterable[PresentationBinding]
    ) -> None:
        """Resolve every C-01 presentation ref against registered C-02 truth."""
        _app_identifier(app_id, label="presentation App id")
        rows = tuple(bindings)
        for binding in rows:
            record = self.require(binding.truth_ref)
            field_paths = dict(binding.field_bindings)
            canonical_fields = tuple(field_paths)
            if record.id_field not in canonical_fields:
                raise BusinessTruthError(
                    f"{app_id}:{binding.truth_ref} presentation omits canonical id "
                    f"field {record.id_field}"
                )
            if field_paths[record.id_field] != binding.source.path:
                raise BusinessTruthError(
                    f"{app_id}:{binding.truth_ref} source does not select its "
                    "canonical ID binding"
                )
            unknown = set(canonical_fields) - set(record.fields)
            if unknown:
                raise BusinessTruthError(
                    f"{app_id}:{binding.truth_ref} presents unknown canonical fields: "
                    f"{sorted(unknown)}"
                )
