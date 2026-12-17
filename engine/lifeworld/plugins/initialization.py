"""Provider-declared background facts and their immutable assembly sources.

The Engine validates types and contributor identity. The provider initializer
validates business rules and accepts each fact in the transaction that creates
its records. Facts are never written into a provider's tables by the compiler.
"""

from copy import deepcopy
import re

from lifeworld.authoring.schema import validate_schema, validate_value
from lifeworld.composition.values import digest


def initialization_contracts(value):
    if type(value) is not dict:
        raise ValueError("initialization_contracts must be an object")
    for name, row in value.items():
        if type(name) is not str or not re.fullmatch(r"[a-z][a-z0-9_.-]*", name):
            raise ValueError("Initialization contracts require stable names")
        if type(row) is not dict or set(row) != {"contributors", "input_schema"}:
            raise ValueError(
                "Initialization contracts require contributors and input_schema"
            )
        kinds = row["contributors"]
        if (
            type(kinds) is not list
            or not kinds
            or any(type(kind) is not str for kind in kinds)
            or len(set(kinds)) != len(kinds)
            or set(kinds) - {"person", "organization", "app", "package"}
        ):
            raise ValueError("Invalid initialization contributor kinds")
        schema = row["input_schema"]
        validate_schema(schema, path="initialization_contracts/" + name)
        if (
            schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
        ):
            raise ValueError("Initial fact payloads require a closed object schema")
    return deepcopy(value)


def fact_definitions(value):
    if type(value) is not dict:
        raise ValueError(
            "Initial fact definitions must be an object keyed by fact name"
        )
    for key, row in value.items():
        if (
            type(key) is not str
            or not key
            or type(row) is not dict
            or set(row) != {"contract", "payload"}
        ):
            raise ValueError("Initial facts require a key, contract and payload")
        if (
            type(row["contract"]) is not str
            or not row["contract"]
            or type(row["payload"]) is not dict
        ):
            raise ValueError("Invalid initial fact contract or payload")
    return deepcopy(value)


def sourced_fact(source, key, definition):
    fact_definitions({key: definition})
    value = {"source": deepcopy(source), "key": key, **deepcopy(definition)}
    return {"fact_id": digest(value), **value}


def validate_initial_facts(contracts, facts):
    initialization_contracts(contracts)
    if type(facts) is not list:
        raise ValueError("Initial facts must be a list")
    seen = set()
    for fact in facts:
        if type(fact) is not dict or set(fact) != {
            "fact_id",
            "source",
            "key",
            "contract",
            "payload",
        }:
            raise ValueError("Invalid sourced initial fact")
        source = fact["source"]
        if type(source) is not dict or set(source) != {
            "kind",
            "ref",
            "package_id",
            "content_digest",
            "instance_id",
        }:
            raise ValueError("Initial facts require an immutable source")
        if any(
            type(value) is not str or (not value and key != "instance_id")
            for key, value in source.items()
        ):
            raise ValueError("Invalid initial fact source identity")
        if not re.fullmatch(r"[0-9a-f]{64}", source["content_digest"]):
            raise ValueError("Initial fact source requires its exact content digest")
        definition = {key: fact[key] for key in ("contract", "payload")}
        expected = sourced_fact(source, fact["key"], definition)
        identity = (source["kind"], source["ref"], source["instance_id"], fact["key"])
        if fact != expected or identity in seen:
            raise ValueError("Initial fact has a changed or duplicate source identity")
        seen.add(identity)
        spec = contracts.get(fact["contract"])
        if spec is None or source["kind"] not in spec["contributors"]:
            raise ValueError(
                "Provider does not accept this initial fact contributor or contract"
            )
        validate_value(
            fact["payload"], spec["input_schema"], path="initial_facts/" + fact["key"]
        )
    return deepcopy(facts)


def receipt(fact):
    return {
        key: deepcopy(fact[key]) for key in ("fact_id", "source", "key", "contract")
    } | {"payload_digest": digest(fact["payload"])}
