"""Resource scopes shared by App, SDK, Actor and organization ingress.

A routing label never substitutes for the resources in the business payload.
One grant must cover the complete operation, including array members.
"""

from collections.abc import Mapping


def _values(value, path):
    if not path:
        if value not in (None, ""):
            if not isinstance(value, str):
                raise ValueError("resource references must be strings")
            yield value
        return
    field, *rest = path
    many = field.endswith("[]")
    field = field[:-2] if many else field
    if not isinstance(value, Mapping) or field not in value:
        return
    child = value[field]
    if many:
        if not isinstance(child, list):
            raise ValueError("resource reference collection must be an array")
        for item in child:
            yield from _values(item, rest)
    else:
        yield from _values(child, rest)


def payload_resource_refs(name, payload):
    from .contracts import RESOURCE_INPUTS

    return tuple(
        dict.fromkeys(
            (value if prefix and value.startswith(prefix) else prefix + value)
            for path, prefix in RESOURCE_INPUTS.get(name, ())
            for value in _values(payload, path.split("."))
        )
    )


def operation_resource_refs(name, payload, resource_ref=""):
    refs = ((resource_ref,) if resource_ref else ()) + payload_resource_refs(
        name, payload
    )
    return tuple(dict.fromkeys(refs)) or ("",)


def select_grant(permissions, name, payload, resource_ref="", *, resolve=None):
    from ..apps.kernel_protocol import CapabilityDenied

    try:
        refs = operation_resource_refs(name, payload, resource_ref)
    except ValueError as exc:
        raise CapabilityDenied(str(exc)) from exc
    for grant in permissions.kernel:
        if allows_resources(grant, name, refs, resolve=resolve):
            return grant
    raise CapabilityDenied(
        f"app {permissions.app_id!r} has no single grant for {name!r} "
        f"on all requested resources: {refs!r}"
    )


def allows_resources(grant, name, refs, *, resolve=None):
    def aliases(ref):
        values = set(resolve(ref) if resolve is not None else (ref,))
        # Capacity contracts historically carry the bare owner key, while App
        # routing uses its resource: envelope. Both denote exactly the same key.
        if name in {"capacity.read", "capacity.reserve", "capacity.release"}:
            raw = ref.removeprefix("resource:")
            values.update((raw, "resource:" + raw))
        return values

    return all(any(grant.allows(name, alias) for alias in aliases(ref)) for ref in refs)


def reference_expressions(name, payload):
    """Resolve declared reference paths in authoring expressions, without guesses."""
    from .contracts import RESOURCE_INPUTS

    def descend(value, path):
        if not path:
            yield value
            return
        if isinstance(value, dict) and any(str(key).startswith("$") for key in value):
            yield None  # A dynamic parent requires an explicit author scope.
            return
        field, *rest = path
        many = field.endswith("[]")
        field = field[:-2] if many else field
        if not isinstance(value, dict) or field not in value:
            return
        child = value[field]
        if many:
            if not isinstance(child, list):
                yield None
                return
            for item in child:
                yield from descend(item, rest)
        else:
            yield from descend(child, rest)

    for path, prefix in RESOURCE_INPUTS.get(name, ()):
        for value in descend(payload, path.split(".")):
            if value is None:
                yield None
            elif prefix and not (isinstance(value, str) and value.startswith(prefix)):
                yield {"$concat": [prefix, value]}
            else:
                yield value
