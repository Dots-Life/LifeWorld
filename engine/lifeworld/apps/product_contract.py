"""Current executable product contract schema for LifeWorld Apps.

This module is side-effect free: it validates only declared package/public protocol
metadata. Runtime result-path and stable-ID audits live in the coverage test helper.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Protocol


class ProductContractError(ValueError):
    """The single current App product contract is malformed."""


class ProductOperation(Protocol):
    name: str
    interaction_kind: str
    view_model: tuple[str, ...]
    input_adapter: tuple[tuple[str, str], ...]
    ui: dict[str, Any]
    provider_scope: dict[str, Any]

    def payload_field(self, product_field: str) -> str: ...


class ProductInteraction(Protocol):
    screens: tuple[str, ...]
    operations: tuple[ProductOperation, ...]
    public_collections: tuple[str, ...]

    def operation(self, name: str) -> ProductOperation: ...


def _reject_unknown(value: dict[str, Any], allowed: set[str], *, label: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise ProductContractError(f"unknown {label} fields: {sorted(unknown)}")


_PRODUCT_JOURNEY_PHASES = (
    "discovery",
    "detail",
    "selection",
    "confirmation",
    "status",
    "notification",
    "cancellation",
    "recovery",
)
_SELECTION_SCOPES = {"current_user", "current_provider", "public_catalog"}
_SELECTION_REVALIDATION = {"authoritative_on_submit"}
_PUBLIC_SOURCE_KINDS = {"collection", "query"}
_GENERIC_PHASE_MARKERS = (
    "没有独立",
    "由当前权威页面",
    "无需额外",
    "not applicable",
)


@dataclass(frozen=True)
class AppPublicSource:
    kind: str
    app_id: str
    path: str
    operation: str = ""
    collection: str = ""

    def public_dict(self) -> dict[str, str]:
        value = {"kind": self.kind, "app_id": self.app_id}
        if self.kind == "query":
            value["operation"] = self.operation
        else:
            value["collection"] = self.collection
        value["path"] = self.path
        return value


@dataclass(frozen=True)
class AppPresentationBinding:
    """Bind one central business truth to this App's public read protocol."""

    truth_ref: str
    source: AppPublicSource
    field_bindings: tuple[tuple[str, str], ...]

    def public_dict(self) -> dict[str, Any]:
        return {
            "truth_ref": self.truth_ref,
            "source": self.source.public_dict(),
            "field_bindings": dict(self.field_bindings),
        }


@dataclass(frozen=True)
class AppSelectionBinding:
    operation: str
    field: str
    source_id_field: str
    source: AppPublicSource
    scope: str
    revalidation: str

    def public_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "field": self.field,
            "source_id_field": self.source_id_field,
            "source": self.source.public_dict(),
            "scope": self.scope,
            "revalidation": self.revalidation,
        }


@dataclass(frozen=True)
class AppProductContract:
    mental_model: str
    entry_screen: str
    navigation: tuple[tuple[str, str], ...]
    journey: tuple[tuple[str, tuple[str, ...]], ...]
    phase_exemptions: tuple[tuple[str, str], ...]
    notification: str
    error_recovery: str
    presentation_bindings: tuple[AppPresentationBinding, ...]
    selection_bindings: tuple[AppSelectionBinding, ...]

    def public_dict(self) -> dict[str, Any]:
        return {
            "mental_model": self.mental_model,
            "entry_screen": self.entry_screen,
            "navigation": {screen: label for screen, label in self.navigation},
            "journey": {phase: list(names) for phase, names in self.journey},
            "phase_exemptions": {
                phase: reason for phase, reason in self.phase_exemptions
            },
            "notification": self.notification,
            "error_recovery": self.error_recovery,
            "presentation_bindings": [
                binding.public_dict() for binding in self.presentation_bindings
            ],
            "selection_bindings": [
                binding.public_dict() for binding in self.selection_bindings
            ],
        }


def _required_text(value: Any, *, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ProductContractError(f"{label} must be a canonical non-empty string")
    return value


def _qualified_identifier(value: Any, *, label: str) -> str:
    text = _required_text(value, label=label)
    if not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+", text):
        raise ProductContractError(f"{label} must be a qualified identifier")
    return text


def _public_source_spec(
    value: Any,
    *,
    app_id: str,
    interaction: ProductInteraction,
    label: str,
) -> AppPublicSource:
    if not isinstance(value, dict):
        raise ProductContractError(f"{label} must be an object")
    kind = value.get("kind")
    if type(kind) is not str or kind not in _PUBLIC_SOURCE_KINDS:
        raise ProductContractError(f"{label}.kind is invalid")
    allowed = {"kind", "app_id", "path", "operation"}
    if kind == "collection":
        allowed = {"kind", "app_id", "path", "collection"}
    _reject_unknown(value, allowed, label=label)
    source_app_id = _required_text(value.get("app_id"), label=f"{label}.app_id")
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", source_app_id):
        raise ProductContractError(f"{label}.app_id is invalid")
    if source_app_id != app_id:
        raise ProductContractError(f"{label} must use this App's public protocol")
    path = _required_text(value.get("path"), label=f"{label}.path")
    operation = ""
    collection = ""
    if kind == "query":
        if not re.fullmatch(
            r"[a-z][a-z0-9_]*(?:\[\])?(?:\.[a-z][a-z0-9_]*)?",
            path,
        ):
            raise ProductContractError(
                f"{label}.path is not an exact query result path"
            )
        operation = _required_text(value.get("operation"), label=f"{label}.operation")
        try:
            source_operation = interaction.operation(operation)
        except ValueError as exc:
            raise ProductContractError(f"{label} references an unknown query") from exc
        if source_operation.interaction_kind != "query":
            raise ProductContractError(f"{label} source operation must be a query")
        root_field = path.split(".", 1)[0].removesuffix("[]")
        if root_field not in source_operation.view_model:
            raise ProductContractError(f"{label}.path is outside the query view model")
    else:
        collection = _required_text(
            value.get("collection"), label=f"{label}.collection"
        )
        if collection not in interaction.public_collections:
            raise ProductContractError(
                f"{label} references an unknown public collection"
            )
        if not re.fullmatch(r"\[\]\.[a-z][a-z0-9_]*", path):
            raise ProductContractError(
                f"{label}.path must select one exact collection item field"
            )
    path_parts = path.replace("[]", "").split(".")
    if not path_parts or not all(
        re.fullmatch(r"[a-z][a-z0-9_]*", part) for part in path_parts if part
    ):
        raise ProductContractError(f"{label}.path is invalid")
    return AppPublicSource(kind, source_app_id, path, operation, collection)


def _presentation_bindings(
    rows: Any, *, app_id: str, interaction: ProductInteraction
) -> tuple[AppPresentationBinding, ...]:
    if not isinstance(rows, list):
        raise ProductContractError(
            "product_contract.presentation_bindings must be a list"
        )
    bindings = []
    seen = set()
    for index, row in enumerate(rows):
        label = f"product_contract.presentation_bindings[{index}]"
        if not isinstance(row, dict):
            raise ProductContractError(f"{label} must be an object")
        _reject_unknown(
            row,
            {"truth_ref", "source", "field_bindings"},
            label=label,
        )
        truth_ref = _qualified_identifier(
            row.get("truth_ref"), label=f"{label}.truth_ref"
        )
        source = _public_source_spec(
            row.get("source"),
            app_id=app_id,
            interaction=interaction,
            label=f"{label}.source",
        )
        fields = row.get("field_bindings")
        if not isinstance(fields, dict) or not fields:
            raise ProductContractError(
                f"{label}.field_bindings must be a non-empty object"
            )
        field_rows = []
        for canonical_field in sorted(fields):
            if type(canonical_field) is not str or not re.fullmatch(
                r"[a-z][a-z0-9_]*", canonical_field
            ):
                raise ProductContractError(
                    f"{label}.field_bindings has an invalid canonical field"
                )
            field_path = _required_text(
                fields[canonical_field],
                label=f"{label}.field_bindings.{canonical_field}",
            )
            source_value = source.public_dict()
            source_value["path"] = field_path
            _public_source_spec(
                source_value,
                app_id=app_id,
                interaction=interaction,
                label=f"{label}.field_bindings.{canonical_field}",
            )
            field_rows.append((canonical_field, field_path))
        if source.path not in dict(field_rows).values():
            raise ProductContractError(
                f"{label}.source must select one declared presentation field"
            )
        key = (
            truth_ref,
            source.kind,
            source.operation,
            source.collection,
            source.path,
        )
        if key in seen:
            raise ProductContractError(f"{label} duplicates a presentation binding")
        seen.add(key)
        bindings.append(AppPresentationBinding(truth_ref, source, tuple(field_rows)))
    return tuple(
        sorted(
            bindings,
            key=lambda item: (
                item.truth_ref,
                item.source.kind,
                item.source.operation,
                item.source.collection,
                item.source.path,
            ),
        )
    )


def parse_product_contract(
    value: Any, interaction: ProductInteraction, *, app_id: str
) -> AppProductContract:
    if not isinstance(value, dict):
        raise ProductContractError("App Packages require a product_contract object")
    _reject_unknown(
        value,
        {
            "mental_model",
            "entry_screen",
            "navigation",
            "journey",
            "phase_exemptions",
            "notification",
            "error_recovery",
            "presentation_bindings",
            "selection_bindings",
        },
        label="product_contract",
    )
    mental_model = _required_text(
        value.get("mental_model"), label="product_contract.mental_model"
    )
    entry_screen = _required_text(
        value.get("entry_screen"), label="product_contract.entry_screen"
    )
    if entry_screen not in interaction.screens:
        raise ProductContractError("product_contract.entry_screen is not a screen")
    navigation = value.get("navigation")
    if not isinstance(navigation, dict) or set(navigation) != set(interaction.screens):
        raise ProductContractError(
            "product_contract.navigation must exactly cover screens"
        )
    navigation_rows = tuple(
        (screen, _required_text(navigation[screen], label=f"navigation.{screen}"))
        for screen in interaction.screens
    )

    journey = value.get("journey")
    if not isinstance(journey, dict) or set(journey) != set(_PRODUCT_JOURNEY_PHASES):
        raise ProductContractError("product_contract.journey must declare every phase")
    operation_names = {operation.name for operation in interaction.operations}
    journey_rows = []
    referenced = []
    for phase in _PRODUCT_JOURNEY_PHASES:
        names = journey[phase]
        if (
            not isinstance(names, list)
            or not all(
                type(name) is str and name and name == name.strip() for name in names
            )
            or len(names) != len(set(names))
        ):
            raise ProductContractError(f"product_contract.journey.{phase} is invalid")
        if set(names) - operation_names:
            raise ProductContractError(
                f"product_contract.journey.{phase} has unknown operations"
            )
        journey_rows.append((phase, tuple(names)))
        referenced.extend(names)
    if set(referenced) != operation_names:
        raise ProductContractError(
            "product_contract.journey leaves operations unreviewed"
        )
    duplicates = sorted(name for name in operation_names if referenced.count(name) != 1)
    if duplicates:
        raise ProductContractError(
            "product_contract.journey must classify every operation exactly once: "
            f"{duplicates}"
        )
    exemptions = value.get("phase_exemptions")
    empty_phases = {phase for phase, names in journey_rows if not names}
    if not isinstance(exemptions, dict) or set(exemptions) != empty_phases:
        raise ProductContractError("phase_exemptions must exactly explain empty phases")
    exemption_rows = []
    for phase in _PRODUCT_JOURNEY_PHASES:
        if phase not in empty_phases:
            continue
        reason = _required_text(exemptions[phase], label=f"phase_exemptions.{phase}")
        if len(reason) < 12 or any(
            marker.lower() in reason.lower() for marker in _GENERIC_PHASE_MARKERS
        ):
            raise ProductContractError(
                f"phase_exemptions.{phase} is a generic placeholder"
            )
        exemption_rows.append((phase, reason))

    presentation_bindings = _presentation_bindings(
        value.get("presentation_bindings"),
        app_id=app_id,
        interaction=interaction,
    )

    picker_fields = {
        (operation.name, product_name)
        for operation in interaction.operations
        if operation.interaction_kind != "query"
        for product_name, _payload_name in operation.input_adapter
        if operation.ui["fields"][product_name].get("control") == "entity_picker"
    }
    binding_rows = value.get("selection_bindings")
    if not isinstance(binding_rows, list):
        raise ProductContractError("product_contract.selection_bindings must be a list")
    bindings = []
    bound_fields = set()
    operations = {operation.name: operation for operation in interaction.operations}
    for index, row in enumerate(binding_rows):
        label = f"product_contract.selection_bindings[{index}]"
        if not isinstance(row, dict):
            raise ProductContractError(f"{label} must be an object")
        _reject_unknown(
            row,
            {
                "operation",
                "field",
                "source_id_field",
                "source",
                "scope",
                "revalidation",
            },
            label=label,
        )
        operation_name = _required_text(
            row.get("operation"), label=f"{label}.operation"
        )
        field_name = _required_text(row.get("field"), label=f"{label}.field")
        source_id_field = _required_text(
            row.get("source_id_field"), label=f"{label}.source_id_field"
        )
        if not re.fullmatch(r"[a-z][a-z0-9_]*", source_id_field):
            raise ProductContractError(f"{label}.source_id_field is invalid")
        key = (operation_name, field_name)
        if key not in picker_fields or key in bound_fields:
            raise ProductContractError(
                f"invalid selection binding: {operation_name}.{field_name}"
            )
        operation = operations[operation_name]
        operation.payload_field(field_name)
        source = _public_source_spec(
            row.get("source"),
            app_id=app_id,
            interaction=interaction,
            label=f"{label}.source",
        )
        if source.path.rsplit(".", 1)[-1] != source_id_field:
            raise ProductContractError(
                f"{label}.source does not expose source_id_field"
            )
        scope = row.get("scope")
        revalidation = row.get("revalidation")
        if type(scope) is not str or scope not in _SELECTION_SCOPES:
            raise ProductContractError(f"{label}.scope is invalid")
        if type(revalidation) is not str or revalidation not in _SELECTION_REVALIDATION:
            raise ProductContractError(f"{label}.revalidation is invalid")
        if scope == "current_provider" and not operation.provider_scope:
            raise ProductContractError(f"{label}.scope has no provider boundary")
        bindings.append(
            AppSelectionBinding(
                operation_name,
                field_name,
                source_id_field,
                source,
                scope,
                revalidation,
            )
        )
        bound_fields.add(key)
    if bound_fields != picker_fields:
        raise ProductContractError(
            "selection_bindings must cover every selecting command"
        )

    return AppProductContract(
        mental_model=mental_model,
        entry_screen=entry_screen,
        navigation=navigation_rows,
        journey=tuple(journey_rows),
        phase_exemptions=tuple(exemption_rows),
        notification=_required_text(
            value.get("notification"), label="product_contract.notification"
        ),
        error_recovery=_required_text(
            value.get("error_recovery"), label="product_contract.error_recovery"
        ),
        presentation_bindings=presentation_bindings,
        selection_bindings=tuple(
            sorted(bindings, key=lambda item: (item.operation, item.field))
        ),
    )
