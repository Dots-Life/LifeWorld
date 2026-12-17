"""Physical release of stock and delivery; commercial terms belong to packages."""

from ..authoring.schema import array_schema, object_schema

ID = {"type": "string", "minLength": 1}
TEXT = {"type": "string"}


def record(**fields):
    return object_schema(fields, list(fields))


ITEM = record(
    name=ID,
    quantity={"type": "integer", "minimum": 1, "maximum": 10000},
    inventory_ref=ID,
)
DISPATCH = record(
    order_id=ID,
    business_ref=ID,
    customer_ref=ID,
    merchant_ref=ID,
    origin=ID,
    destination=ID,
    mode={"type": "string", "enum": ["local", "network"]},
    items={**array_schema(ITEM), "minItems": 1, "maxItems": 100},
)
CHECK = record(available={"type": "boolean"}, code=TEXT, reason=TEXT)
RESULT = record(order_id=ID, status=ID)
CANCEL = record(order_id=ID, reason=TEXT)

CONTRACTS = {
    "fulfillment.dispatch.check": ("query", DISPATCH, CHECK),
    "fulfillment.dispatch": ("command", DISPATCH, RESULT),
    "fulfillment.dispatch.cancel": ("command", CANCEL, RESULT),
}
RESOURCE_INPUTS = {
    name: (
        ("merchant_ref", "organization:"),
        ("origin", "place:"),
        ("destination", "place:"),
        ("items[].inventory_ref", "inventory:"),
    )
    for name in ("fulfillment.dispatch.check", "fulfillment.dispatch")
}
RESOURCE_INPUTS["fulfillment.dispatch.cancel"] = (("order_id", "fulfillment:"),)
