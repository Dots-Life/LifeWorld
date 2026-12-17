from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable

import pytest

from lifeworld.core.business_truth import (
    STATELESS_LIFECYCLE,
    BusinessCorrelationContract,
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    BusinessTruthRegistry,
    command_trigger,
    reference_field,
    scalar_field,
    typed_extension_field,
)
from lifeworld.core.capability_evidence import (
    CAPABILITY_REALIZATION_SET_CONTRACT,
    AllOfRequirement,
    AnyOfRequirement,
    CapabilityEvidenceError,
    CapabilityEvidenceRegistry,
    CapabilityReferenceResolver,
    CapabilityRequirement,
    foundation_capability_declaration,
)


def _stateful_record(
    record_type: str,
    id_field: str,
    *,
    extra_fields: tuple[str, ...],
    pending_state: str,
    completed_state: str,
) -> BusinessRecordContract:
    namespace, local_name = record_type.split(".", 1)
    fields = tuple(sorted({id_field, "capability_tags", "status", *extra_fields}))
    field_contracts = tuple(
        typed_extension_field(name, CAPABILITY_REALIZATION_SET_CONTRACT)
        if name == "capability_tags"
        else scalar_field(name, "scalar.identifier")
        if name == id_field
        else scalar_field(name, "scalar.state")
        if name == "status"
        else reference_field(name, "catalog.product", optional=True)
        if name == "product_id"
        else scalar_field(name, "scalar.identifier")
        for name in fields
    )
    create = f"{namespace}.{local_name}.create"
    complete = f"{namespace}.{local_name}.complete"
    return BusinessRecordContract(
        record_type=record_type,
        id_field=id_field,
        field_contracts=field_contracts,
        lifecycle=BusinessLifecycle(
            state_field="status",
            states=tuple(sorted((completed_state, pending_state))),
            initial_states=(pending_state,),
            terminal_states=(completed_state,),
            effects=(
                BusinessStateEffect(command_trigger(create), "", pending_state, False),
                BusinessStateEffect(
                    command_trigger(complete), pending_state, completed_state, False
                ),
            ),
        ),
        projections=(
            BusinessProjection(
                query=f"{namespace}.{local_name}.read",
                result_path="records[]",
                fields=fields,
            ),
        ),
    )


def _register_record(
    registry: BusinessTruthRegistry,
    record: BusinessRecordContract,
    *,
    correlations: tuple[BusinessCorrelationContract, ...] = (),
) -> None:
    namespace, local_name = record.record_type.split(".", 1)
    queries = {f"{namespace}.{local_name}.read": namespace}
    registry.register_system(
        namespace,
        (record,),
        correlations,
        query_producers=queries,
    )


@pytest.fixture
def truth_registry() -> BusinessTruthRegistry:
    registry = BusinessTruthRegistry()
    taxonomy = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(), truth_registry=registry
    )
    registry.register_value_contract(
        CAPABILITY_REALIZATION_SET_CONTRACT,
        taxonomy.validate_realization_set,
    )
    product = BusinessRecordContract(
        record_type="catalog.product",
        id_field="product_id",
        field_contracts=(
            typed_extension_field(
                "capability_tags", CAPABILITY_REALIZATION_SET_CONTRACT
            ),
            scalar_field("product_id", "scalar.identifier"),
        ),
        lifecycle=STATELESS_LIFECYCLE,
        projections=(
            BusinessProjection(
                query="catalog.product.read",
                result_path="records[]",
                fields=("capability_tags", "product_id"),
            ),
        ),
    )
    _register_record(registry, product)

    order = _stateful_record(
        "orders.order",
        "order_id",
        extra_fields=("product_id",),
        pending_state="pending",
        completed_state="delivered",
    )
    _register_record(
        registry,
        order,
        correlations=(
            BusinessCorrelationContract(
                correlation_type="orders.order_product",
                source_record="orders.order",
                source_field="product_id",
                target_record="catalog.product",
                target_field="product_id",
                cardinality="many_to_one",
                presence="required_when_states",
                required_when_states=("delivered",),
            ),
        ),
    )
    for record in (
        _stateful_record(
            "communication.message",
            "message_id",
            extra_fields=(),
            pending_state="queued",
            completed_state="delivered",
        ),
        _stateful_record(
            "payments.settlement",
            "payment_ref",
            extra_fields=(),
            pending_state="pending",
            completed_state="posted",
        ),
        _stateful_record(
            "reservations.reservation",
            "reservation_id",
            extra_fields=(),
            pending_state="pending",
            completed_state="confirmed",
        ),
        _stateful_record(
            "services.service",
            "service_id",
            extra_fields=(),
            pending_state="pending",
            completed_state="completed",
        ),
    ):
        _register_record(registry, record)
    return registry


def _source(
    truth_ref: str,
    required_fields: list[str],
    lifecycle_states: list[str],
    *,
    realization_field: str | None = "capability_tags",
) -> dict[str, Any]:
    return {
        "truth_ref": truth_ref,
        "required_fields": required_fields,
        "lifecycle_states": lifecycle_states,
        "realization_field": realization_field,
        "provenance": {"kind": "owner_record_identity"},
    }


def _single_source_evidence(
    evidence_id: str,
    capability_id: str,
    truth_ref: str,
    record_id: str,
    completed_state: str,
) -> dict[str, Any]:
    return {
        "evidence_id": evidence_id,
        "capability_id": capability_id,
        "sources": [
            _source(
                truth_ref,
                sorted(("capability_tags", record_id, "status")),
                [completed_state],
            )
        ],
        "correlations": [],
    }


def _catalog_with_evidence() -> dict[str, Any]:
    declaration = foundation_capability_declaration()
    evidence = [
        _single_source_evidence(
            "care.medication_reminder.completed",
            "care.medication_reminder",
            "services.service",
            "service_id",
            "completed",
        ),
        _single_source_evidence(
            "medical.followup.confirmed",
            "medical.followup",
            "reservations.reservation",
            "reservation_id",
            "confirmed",
        ),
        _single_source_evidence(
            "notification.message.delivered",
            "notification.message.delivery",
            "communication.message",
            "message_id",
            "delivered",
        ),
        {
            "evidence_id": "nutrition.meal.ready_delivery",
            "capability_id": "nutrition.meal.ready_to_eat",
            "sources": [
                _source(
                    "catalog.product",
                    ["capability_tags", "product_id"],
                    [],
                ),
                _source(
                    "orders.order",
                    ["order_id", "product_id", "status"],
                    ["delivered"],
                    realization_field=None,
                ),
            ],
            "correlations": ["orders.order_product"],
        },
        _single_source_evidence(
            "nutrition.meal.ready_service",
            "nutrition.meal.ready_to_eat",
            "services.service",
            "service_id",
            "completed",
        ),
        _single_source_evidence(
            "payment.settlement.posted",
            "payment.settlement",
            "payments.settlement",
            "payment_ref",
            "posted",
        ),
        _single_source_evidence(
            "procurement.goods.delivered",
            "procurement.goods.acquire",
            "orders.order",
            "order_id",
            "delivered",
        ),
    ]
    declaration["evidence_contracts"] = sorted(
        evidence, key=lambda row: row["evidence_id"]
    )
    return declaration


def _capability_leaf(
    capability_id: str,
    amount: int,
    unit: str,
    qualifiers: dict[str, Any],
) -> dict[str, Any]:
    return {
        "capability": {
            "capability_id": capability_id,
            "minimum": {"amount": amount, "unit": unit},
            "qualifiers": qualifiers,
        }
    }


def test_foundation_taxonomy_is_reusable_and_strictly_typed() -> None:
    declaration = foundation_capability_declaration()
    registry = CapabilityEvidenceRegistry.from_dict(
        declaration, truth_registry=BusinessTruthRegistry()
    )

    assert tuple(registry.capabilities) == tuple(sorted(registry.capabilities))
    assert set(registry.capabilities) == {
        "artifact.text.delivery",
        "care.medication_reminder",
        "care.mobility_assistance",
        "care.home_visit",
        "medical.followup",
        "notification.message.delivery",
        "nutrition.food.staple",
        "nutrition.food.vegetable",
        "nutrition.meal.ready_to_eat",
        "payment.settlement",
        "procurement.goods.acquire",
    }
    assert registry.evidence_contracts == {}
    assert all(
        "app" not in definition.to_dict()
        for definition in registry.capabilities.values()
    )

    tag = registry.parse_realization_tag(
        {
            "capability_id": "nutrition.meal.ready_to_eat",
            "measure": {"amount": 2, "unit": "serving"},
            "qualifiers": {
                "light_diet": True,
                "postoperative_compatible": True,
            },
        }
    )
    assert tag.to_dict()["measure"] == {"amount": 2, "unit": "serving"}
    assert tag.to_dict()["qualifiers"]["postoperative_compatible"] is True


def _home_visit_realization() -> dict[str, Any]:
    return {
        "capability_id": "care.home_visit",
        "measure": {"amount": 120, "unit": "minute"},
        "qualifiers": {
            "service_components": ["meal_support", "medication_support"],
            "setting": "home",
        },
    }


def _ready_meal_realization() -> dict[str, Any]:
    return {
        "capability_id": "nutrition.meal.ready_to_eat",
        "measure": {"amount": 2, "unit": "serving"},
        "qualifiers": {
            "light_diet": True,
            "postoperative_compatible": True,
        },
    }


def test_realization_set_is_a_direct_typed_c02_value(
    truth_registry: BusinessTruthRegistry,
) -> None:
    registry = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(),
        truth_registry=BusinessTruthRegistry(),
    )
    value = [_home_visit_realization(), _ready_meal_realization()]

    parsed = registry.parse_realization_set(value)
    assert parsed.to_value() == value
    registry.validate_realization_set(parsed.to_value())

    assert truth_registry.validate_projection_sample(
        "services.service",
        "services.service.read",
        {
            "records": [
                {
                    "capability_tags": [_home_visit_realization()],
                    "service_id": "service:home-visit-001",
                    "status": "completed",
                }
            ]
        },
    ) == ("service:home-visit-001",)


def test_realization_set_rejects_wrappers_strings_and_noncanonical_values() -> None:
    registry = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(),
        truth_registry=BusinessTruthRegistry(),
    )
    home_visit = _home_visit_realization()
    ready_meal = _ready_meal_realization()
    string_enum_set = deepcopy(home_visit)
    string_enum_set["qualifiers"]["service_components"] = "meal_support"
    unordered_enum_set = deepcopy(home_visit)
    unordered_enum_set["qualifiers"]["service_components"] = [
        "medication_support",
        "meal_support",
    ]

    invalid_values = (
        {"realizations": [home_visit]},
        ["care.home_visit"],
        [deepcopy(home_visit), deepcopy(home_visit)],
        [ready_meal, home_visit],
        [string_enum_set],
        [unordered_enum_set],
    )
    for value in invalid_values:
        with pytest.raises(CapabilityEvidenceError):
            registry.validate_realization_set(value)


def test_evidence_compiles_c02_owner_and_allows_equivalent_realizations(
    truth_registry: BusinessTruthRegistry,
) -> None:
    authored = _catalog_with_evidence()
    registry = CapabilityEvidenceRegistry.from_dict(
        authored, truth_registry=truth_registry
    )

    alternatives = registry.evidence_for("nutrition.meal.ready_to_eat")
    assert tuple(row.evidence_id for row in alternatives) == (
        "nutrition.meal.ready_delivery",
        "nutrition.meal.ready_service",
    )
    assert all(
        "owner_ref" not in source
        for evidence in authored["evidence_contracts"]
        for source in evidence["sources"]
    )

    compiled = registry.compiled_projection()
    delivery = next(
        row
        for row in compiled["evidence_contracts"]
        if row["evidence_id"] == "nutrition.meal.ready_delivery"
    )
    assert [source["owner_ref"] for source in delivery["sources"]] == [
        "domain:catalog",
        "domain:orders",
    ]
    assert delivery["correlations"] == ["orders.order_product"]
    assert [source["realization_contract"] for source in delivery["sources"]] == [
        CAPABILITY_REALIZATION_SET_CONTRACT,
        None,
    ]

    covered = {row["capability_id"] for row in compiled["evidence_contracts"]}
    assert {
        "care.medication_reminder",
        "medical.followup",
        "notification.message.delivery",
        "nutrition.meal.ready_to_eat",
        "payment.settlement",
        "procurement.goods.acquire",
    } <= covered


def test_evidence_fails_without_c02_realization_set_field_contract() -> None:
    truth_registry = BusinessTruthRegistry()
    base = _stateful_record(
        "services.service",
        "service_id",
        extra_fields=(),
        pending_state="pending",
        completed_state="completed",
    )
    wrong_contract = BusinessRecordContract(
        record_type=base.record_type,
        id_field=base.id_field,
        field_contracts=(
            typed_extension_field(
                "capability_tags", "services.untyped_capability_tags"
            ),
            scalar_field("service_id", "scalar.identifier"),
            scalar_field("status", "scalar.state"),
        ),
        lifecycle=base.lifecycle,
        projections=base.projections,
    )
    _register_record(truth_registry, wrong_contract)

    declaration = foundation_capability_declaration()
    declaration["evidence_contracts"] = [
        _single_source_evidence(
            "care.medication_reminder.completed",
            "care.medication_reminder",
            "services.service",
            "service_id",
            "completed",
        )
    ]
    with pytest.raises(
        CapabilityEvidenceError,
        match="must be a typed extension using capability.realization_set",
    ):
        CapabilityEvidenceRegistry.from_dict(declaration, truth_registry=truth_registry)


def test_objective_composes_capabilities_without_implementation_ids() -> None:
    registry = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(),
        truth_registry=BusinessTruthRegistry(),
    )
    diet = {"light_diet": True, "postoperative_compatible": True}
    requirement = registry.parse_objective_requirement(
        {
            "requirement_id": "care.meal_continuity",
            "expression": {
                "all_of": [
                    {
                        "any_of": [
                            {
                                "all_of": [
                                    _capability_leaf(
                                        "nutrition.food.staple", 1, "serving", diet
                                    ),
                                    _capability_leaf(
                                        "nutrition.food.vegetable",
                                        1,
                                        "serving",
                                        diet,
                                    ),
                                ]
                            },
                            _capability_leaf(
                                "nutrition.meal.ready_to_eat", 2, "serving", diet
                            ),
                        ]
                    },
                    _capability_leaf("nutrition.meal.ready_to_eat", 1, "serving", diet),
                ]
            },
        }
    )

    assert isinstance(requirement.expression, AllOfRequirement)
    assert {type(child) for child in requirement.expression.children} == {
        AnyOfRequirement,
        CapabilityRequirement,
    }
    serialized = requirement.to_dict()
    assert "app_id" not in repr(serialized)
    assert "evidence_id" not in repr(serialized)
    assert "store" not in repr(serialized)

    resolver: CapabilityReferenceResolver = registry
    assert (
        resolver.require_capability_ref("care.medication_reminder").capability_id
        == "care.medication_reminder"
    )


RegistryMutation = Callable[[dict[str, Any]], None]


def _add_schema_version(value: dict[str, Any]) -> None:
    value["schema_version"] = "1"


def _make_capability_id_bool(value: dict[str, Any]) -> None:
    value["capabilities"][0]["capability_id"] = True


def _make_capability_id_numeric(value: dict[str, Any]) -> None:
    value["capabilities"][0]["capability_id"] = 7


def _make_capability_id_noncanonical(value: dict[str, Any]) -> None:
    value["capabilities"][0]["capability_id"] = " artifact.text.delivery"


def _make_measure_unknown(value: dict[str, Any]) -> None:
    value["capabilities"][0]["measure"]["unit"] = "paragraph"


def _make_qualifier_bool_coercion(value: dict[str, Any]) -> None:
    value["capabilities"][0]["qualifiers"][0]["required"] = 1


def _make_enum_values_noncanonical(value: dict[str, Any]) -> None:
    values = value["capabilities"][0]["qualifiers"][0]["allowed_values"]
    value["capabilities"][0]["qualifiers"][0]["allowed_values"] = list(reversed(values))


def _make_capabilities_noncanonical(value: dict[str, Any]) -> None:
    value["capabilities"][0], value["capabilities"][1] = (
        value["capabilities"][1],
        value["capabilities"][0],
    )


@pytest.mark.parametrize(
    "mutate",
    (
        _add_schema_version,
        _make_capability_id_bool,
        _make_capability_id_numeric,
        _make_capability_id_noncanonical,
        _make_measure_unknown,
        _make_qualifier_bool_coercion,
        _make_enum_values_noncanonical,
        _make_capabilities_noncanonical,
    ),
)
def test_registry_rejects_noncurrent_or_coerced_declarations(
    mutate: RegistryMutation,
) -> None:
    declaration = foundation_capability_declaration()
    mutate(declaration)
    with pytest.raises(CapabilityEvidenceError):
        CapabilityEvidenceRegistry.from_dict(
            declaration, truth_registry=BusinessTruthRegistry()
        )


TagMutation = Callable[[dict[str, Any]], None]


def _tag_extra_app(value: dict[str, Any]) -> None:
    value["app_id"] = "food"


def _tag_bool_amount(value: dict[str, Any]) -> None:
    value["measure"]["amount"] = True


def _tag_string_amount(value: dict[str, Any]) -> None:
    value["measure"]["amount"] = "1"


def _tag_zero_amount(value: dict[str, Any]) -> None:
    value["measure"]["amount"] = 0


def _tag_wrong_unit(value: dict[str, Any]) -> None:
    value["measure"]["unit"] = "item"


def _tag_missing_qualifier(value: dict[str, Any]) -> None:
    del value["qualifiers"]["light_diet"]


def _tag_unknown_qualifier(value: dict[str, Any]) -> None:
    value["qualifiers"]["app_food_label"] = True


def _tag_string_boolean(value: dict[str, Any]) -> None:
    value["qualifiers"]["light_diet"] = "true"


@pytest.mark.parametrize(
    "mutate",
    (
        _tag_extra_app,
        _tag_bool_amount,
        _tag_string_amount,
        _tag_zero_amount,
        _tag_wrong_unit,
        _tag_missing_qualifier,
        _tag_unknown_qualifier,
        _tag_string_boolean,
    ),
)
def test_realization_tags_fail_closed(mutate: TagMutation) -> None:
    registry = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(),
        truth_registry=BusinessTruthRegistry(),
    )
    tag = {
        "capability_id": "nutrition.meal.ready_to_eat",
        "measure": {"amount": 1, "unit": "serving"},
        "qualifiers": {
            "light_diet": True,
            "postoperative_compatible": True,
        },
    }
    mutate(tag)
    with pytest.raises(CapabilityEvidenceError):
        registry.parse_realization_tag(tag)


EvidenceMutation = Callable[[dict[str, Any]], None]


def _evidence_add_authored_owner(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["owner_ref"] = "domain:services"


def _evidence_unknown_truth(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["truth_ref"] = "artifacts.final_text"


def _evidence_unknown_field(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["required_fields"].append(
        "verifier_hint"
    )


def _evidence_unknown_state(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["lifecycle_states"] = ["promised"]


def _evidence_unknown_realization_field(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["realization_field"] = "free_text_tags"


def _evidence_unsupported_provenance(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["provenance"]["kind"] = (
        "realized_event_chain"
    )


def _evidence_arbitrary_provenance_fields(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["provenance"]["fields"] = ["event_id"]


def _evidence_missing_record_id(value: dict[str, Any]) -> None:
    fields = value["evidence_contracts"][0]["sources"][0]["required_fields"]
    fields.remove("service_id")


def _evidence_empty_lifecycle(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["lifecycle_states"] = []


def _evidence_initial_state_only(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["lifecycle_states"] = ["pending"]


def _evidence_missing_realization(value: dict[str, Any]) -> None:
    value["evidence_contracts"][0]["sources"][0]["realization_field"] = None


@pytest.mark.parametrize(
    "mutate",
    (
        _evidence_add_authored_owner,
        _evidence_unknown_truth,
        _evidence_unknown_field,
        _evidence_unknown_state,
        _evidence_unknown_realization_field,
        _evidence_unsupported_provenance,
        _evidence_arbitrary_provenance_fields,
        _evidence_missing_record_id,
        _evidence_empty_lifecycle,
        _evidence_initial_state_only,
        _evidence_missing_realization,
    ),
)
def test_evidence_sources_fail_closed(
    truth_registry: BusinessTruthRegistry,
    mutate: EvidenceMutation,
) -> None:
    declaration = _catalog_with_evidence()
    declaration["evidence_contracts"] = [declaration["evidence_contracts"][0]]
    mutate(declaration)
    with pytest.raises(CapabilityEvidenceError):
        CapabilityEvidenceRegistry.from_dict(declaration, truth_registry=truth_registry)


def test_final_text_evidence_fails_without_c02_truth_owner(
    truth_registry: BusinessTruthRegistry,
) -> None:
    declaration = foundation_capability_declaration()
    declaration["evidence_contracts"] = [
        _single_source_evidence(
            "artifact.text.final_handoff",
            "artifact.text.delivery",
            "artifacts.final_text",
            "artifact_id",
            "delivered",
        )
    ]
    with pytest.raises(
        CapabilityEvidenceError, match="unknown business truth reference"
    ):
        CapabilityEvidenceRegistry.from_dict(declaration, truth_registry=truth_registry)


def test_multisource_evidence_requires_registered_connected_correlations(
    truth_registry: BusinessTruthRegistry,
) -> None:
    declaration = _catalog_with_evidence()
    evidence = next(
        row
        for row in declaration["evidence_contracts"]
        if row["evidence_id"] == "nutrition.meal.ready_delivery"
    )
    evidence["sources"].append(
        _source(
            "services.service",
            ["capability_tags", "service_id", "status"],
            ["completed"],
        )
    )
    with pytest.raises(CapabilityEvidenceError, match="do not connect"):
        CapabilityEvidenceRegistry.from_dict(declaration, truth_registry=truth_registry)

    unknown = _catalog_with_evidence()
    delivery = next(
        row
        for row in unknown["evidence_contracts"]
        if row["evidence_id"] == "nutrition.meal.ready_delivery"
    )
    delivery["correlations"] = ["orders.unknown_join"]
    with pytest.raises(CapabilityEvidenceError, match="unknown C-02 correlation"):
        CapabilityEvidenceRegistry.from_dict(unknown, truth_registry=truth_registry)


ObjectiveMutation = Callable[[dict[str, Any]], None]


def _objective_unknown_capability(value: dict[str, Any]) -> None:
    value["expression"]["capability"]["capability_id"] = "food.app_special"


def _objective_wrong_unit(value: dict[str, Any]) -> None:
    value["expression"]["capability"]["minimum"]["unit"] = "item"


def _objective_bad_qualifier(value: dict[str, Any]) -> None:
    value["expression"]["capability"]["qualifiers"]["store_label"] = "healthy"


def _objective_implementation_id(value: dict[str, Any]) -> None:
    value["expression"]["capability"]["evidence_id"] = "food.order"


@pytest.mark.parametrize(
    "mutate",
    (
        _objective_unknown_capability,
        _objective_wrong_unit,
        _objective_bad_qualifier,
        _objective_implementation_id,
    ),
)
def test_objective_capability_leaf_fails_closed(
    mutate: ObjectiveMutation,
) -> None:
    registry = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(),
        truth_registry=BusinessTruthRegistry(),
    )
    value = {
        "requirement_id": "care.ready_meal",
        "expression": _capability_leaf(
            "nutrition.meal.ready_to_eat",
            1,
            "serving",
            {"postoperative_compatible": True},
        ),
    }
    mutate(value)
    with pytest.raises(CapabilityEvidenceError):
        registry.parse_objective_requirement(value)


@pytest.mark.parametrize("operator", ("all_of", "any_of"))
def test_objective_composition_rejects_single_or_duplicate_children(
    operator: str,
) -> None:
    registry = CapabilityEvidenceRegistry.from_dict(
        foundation_capability_declaration(),
        truth_registry=BusinessTruthRegistry(),
    )
    leaf = _capability_leaf(
        "care.mobility_assistance",
        1,
        "service_occurrence",
        {"care_context": "postoperative"},
    )
    with pytest.raises(CapabilityEvidenceError, match="at least two"):
        registry.parse_objective_requirement(
            {
                "requirement_id": "care.assistance",
                "expression": {operator: [leaf]},
            }
        )
    with pytest.raises(CapabilityEvidenceError, match="duplicates"):
        registry.parse_objective_requirement(
            {
                "requirement_id": "care.assistance",
                "expression": {operator: [deepcopy(leaf), deepcopy(leaf)]},
            }
        )
    medication = _capability_leaf(
        "care.medication_reminder",
        1,
        "service_occurrence",
        {"care_context": "postoperative"},
    )
    with pytest.raises(CapabilityEvidenceError, match="canonically ordered"):
        registry.parse_objective_requirement(
            {
                "requirement_id": "care.assistance",
                "expression": {operator: [leaf, medication]},
            }
        )
