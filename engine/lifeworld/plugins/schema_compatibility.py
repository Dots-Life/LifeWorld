"""Conservative compatibility of a publisher payload and a subscriber contract.

Adapters belong to subscribers. The engine checks the boundary; it never
renames business fields or guesses conversions between organizations.
"""


def require_compatible(provided, accepted, path="payload"):
    def fail(reason):
        raise ValueError(f"{path}: {reason}")

    p = provided.get("type")
    a = accepted.get("type")
    ptypes = set(p if isinstance(p, list) else [p])
    atypes = set(a if isinstance(a, list) else [a])
    if "number" in atypes:
        atypes.add("integer")
    if not ptypes <= atypes:
        fail(f"publisher types {sorted(ptypes)} are not accepted as {sorted(atypes)}")
    if "enum" in accepted and (
        "enum" not in provided
        or not set(map(repr, provided["enum"])) <= set(map(repr, accepted["enum"]))
    ):
        fail("subscriber restricts values the publisher may send")
    for key in ["minimum", "minLength", "minItems"]:
        if key in accepted and (key not in provided or provided[key] < accepted[key]):
            fail("publisher does not guarantee " + key)
    for key in ["maximum", "maxLength", "maxItems"]:
        if key in accepted and (key not in provided or provided[key] > accepted[key]):
            fail("publisher does not guarantee " + key)
    if "object" in ptypes:
        pp = provided.get("properties", {})
        ap = accepted.get("properties", {})
        if not set(accepted.get("required", [])) <= set(provided.get("required", [])):
            fail("required subscriber fields are not guaranteed")
        if accepted.get("additionalProperties") is False and (
            provided.get("additionalProperties", True) is not False or set(pp) - set(ap)
        ):
            fail("subscriber refuses fields the publisher may send")
        for name in set(pp) & set(ap):
            require_compatible(pp[name], ap[name], path + "/" + name)
    if "array" in ptypes:
        require_compatible(
            provided.get("items", {}), accepted.get("items", {}), path + "/*"
        )
    handled = {
        "type",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "title",
        "description",
        "default",
    }
    for key in set(accepted) - handled:
        if provided.get(key) != accepted[key]:
            fail("publisher does not guarantee " + key)
