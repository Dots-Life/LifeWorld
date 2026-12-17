"""Discover the current Engine's explicitly published operation and event schemas."""
from copy import deepcopy


def operations():
    from lifeworld.authoring.contracts import capabilities
    return [contract.as_dict() for _, contract in sorted(capabilities().items())]


def events():
    from lifeworld.core.event_contracts import build_builtin_event_registry
    rows = []
    for contract in build_builtin_event_registry().catalog():
        schema = contract.payload_schema
        properties = {}
        for name, allowed in schema.properties.items():
            field = deepcopy(schema.value_schemas.get(name, {}))
            field.setdefault("type", allowed[0] if len(allowed) == 1 else list(allowed))
            for key, mapping in (("minimum", schema.minimums), ("maximum", schema.maximums), ("enum", schema.enums)):
                if name in mapping:
                    field[key] = list(mapping[name]) if key == "enum" else mapping[name]
            if name in schema.nonempty and field["type"] == "string":
                field.setdefault("minLength", 1)
            properties[name] = field
        rows.append(dict(name=contract.event_type, schema_id=contract.schema_id,
                         payload_schema=dict(type="object", properties=properties,
                                             required=list(schema.required), additionalProperties=schema.allow_extra),
                         producers=list(contract.producer_systems),
                         projectable=contract.projectable, causal_role=contract.causal_role,
                         audience=dict(classification=contract.audience.classification,
                                       public=contract.audience.public,
                                       subject_fields=list(contract.audience.subject_fields),
                                       organization_fields=list(contract.audience.organization_fields),
                                       resource_fields=list(contract.audience.resource_fields))))
    return rows
