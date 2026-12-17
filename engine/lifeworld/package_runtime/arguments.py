"""Validate transport arguments before invoking trusted SDK implementations."""

import inspect
import math
import random

from worldengine_sdk import PluginError


def invalid(message):
    raise PluginError("invalid_sdk_arguments", message)


def bind(function, args, kwargs):
    try:
        arguments = inspect.signature(function).bind(*args, **kwargs)
    except TypeError as exc:
        invalid(str(exc))
    return arguments.arguments


def validate(function, args, kwargs):
    values = bind(function, args, kwargs)
    strings = {
        "name",
        "key",
        "alias",
        "event_type",
        "handler",
        "response_handler",
        "resource_ref",
        "request_id",
        "action_id",
        "challenge_id",
        "app_id",
        "target_app_id",
        "app_origin",
        "account",
        "token",
        "scope",
        "method",
        "display_name",
        "mime",
        "handle",
        "prefix",
        "message",
        "operation",
        "field",
    }
    optional_strings = {"instance_id", "asset_id", "cursor"}
    for name, value in values.items():
        if name in strings and type(value) is not str:
            invalid(f"{name} must be a string")
        if name in optional_strings and value is not None and type(value) is not str:
            invalid(f"{name} must be a string or null")
        if (
            name in {"payload", "data", "where"}
            and value is not None
            and type(value) is not dict
        ):
            invalid(f"{name} must be an object")
        if name == "content" and type(value) is not bytes:
            invalid("content must be bytes")
        if name in {"at_sec", "offset", "limit", "lifetime"} and type(value) is not int:
            invalid(f"{name} must be an integer")
        if name == "expected_revision" and value is not None and type(value) is not int:
            invalid("expected_revision must be an integer or null")
        if name == "replace" and type(value) is not bool:
            invalid("replace must be a boolean")
        if name == "scopes" and (
            type(value) not in {list, tuple}
            or any(type(item) is not str for item in value)
        ):
            invalid("scopes must contain strings")
    return values


def random_call(stream, name, args, kwargs):
    # Native random methods allocate output in the host. Bound the allocation
    # before the call; worker address-space limits cannot protect the host.
    function = getattr(stream, name)
    values = bind(getattr(random.Random(0), name), args, kwargs)
    if name in {"shuffle", "choice", "choices", "sample"}:
        population = values[{"shuffle": "x", "choice": "seq"}.get(name, "population")]
        if type(population) not in {list, tuple} or len(population) > 100000:
            invalid("random population must be an array of at most 100000 items")
    if name in {"sample", "choices", "getrandbits"}:
        count = values.get("k", 1)
        maximum = 1048576 if name == "getrandbits" else 100000
        if type(count) is not int or not 0 <= count <= maximum:
            invalid(f"random count must be an integer in [0, {maximum}]")
    for value in [*args, *kwargs.values()]:
        if type(value) is float and not math.isfinite(value):
            invalid("random parameters must be finite")
    try:
        result = function(*args, **kwargs)
    except (TypeError, ValueError, IndexError, OverflowError) as exc:
        invalid(str(exc))
    return values["x"] if name == "shuffle" else result
