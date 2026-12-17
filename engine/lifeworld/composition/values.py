"""Typed symbolic references shared by template and opening compilation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Callable

from lifeworld.apps.package_schema import AppPackageError

NAME = re.compile(r"[a-z][a-z0-9_-]{0,79}")
LOCAL = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]*")


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise AppPackageError(f"{label}: expected a stable lowercase instance/step key")
    return value


@dataclass(frozen=True)
class Symbol:
    kind: str
    value: Any
    owner: str = ""


class References:
    def __init__(self):
        self.symbols: dict[str, Symbol] = {}
        self.resolvers: dict[str, Callable[[Any], bool]] = {}

    def register_kind(self, kind: str, resolver: Callable[[Any], bool]) -> None:
        if not kind or kind in self.resolvers:
            raise AppPackageError(f"duplicate or empty reference kind: {kind}")
        self.resolvers[kind] = resolver

    def add(
        self, key: str, kind: str, value: Any, *, owner: str = "", verify=False
    ) -> Any:
        if not key or key in self.symbols:
            raise AppPackageError(f"duplicate or empty assembly reference: {key}")
        if verify:
            self.check(kind, value)
        self.symbols[key] = Symbol(kind, deepcopy(value), owner)
        return deepcopy(value)

    def check(self, kind: str, value: Any) -> None:
        resolver = self.resolvers.get(kind)
        if resolver is None or not resolver(value):
            raise AppPackageError(f"unresolved {kind} reference: {value!r}")

    def get(self, key: str, kind: str | None = None) -> Any:
        symbol = self.symbols.get(key)
        if symbol is None:
            raise AppPackageError(f"unknown assembly reference: {key}")
        if kind is not None and symbol.kind != kind:
            raise AppPackageError(f"{key}: expected {kind}, got {symbol.kind}")
        return deepcopy(symbol.value)

    def lock(self) -> dict[str, Any]:
        return {
            k: dict(kind=v.kind, value=deepcopy(v.value), owner=v.owner)
            for k, v in sorted(self.symbols.items())
        }

    @classmethod
    def from_lock(cls, value: Any) -> "References":
        if type(value) is not dict:
            raise AppPackageError("assembly references must be an object")
        result = cls()
        for key, row in value.items():
            if type(row) is not dict or set(row) != {"kind", "value", "owner"}:
                raise AppPackageError(f"invalid assembly reference: {key}")
            if not isinstance(row["kind"], str) or not isinstance(row["owner"], str):
                raise AppPackageError(f"invalid reference metadata: {key}")
            result.add(key, row["kind"], row["value"], owner=row["owner"])
        return result


def references_in(value: Any) -> set[str]:
    if isinstance(value, dict):
        if "$ref" in value:
            if set(value) - {"$ref", "kind"} or not isinstance(value["$ref"], str):
                raise AppPackageError("reference requires $ref and optional kind")
            return {value["$ref"]}
        return (
            set().union(*(references_in(v) for v in value.values())) if value else set()
        )
    if isinstance(value, list):
        return set().union(*(references_in(v) for v in value)) if value else set()
    return set()


def resolve(
    value: Any, refs: References, *, instance_id="", parameters=None, bindings=None
) -> Any:
    if isinstance(value, list):
        return [
            resolve(
                v,
                refs,
                instance_id=instance_id,
                parameters=parameters,
                bindings=bindings,
            )
            for v in value
        ]
    if not isinstance(value, dict):
        return deepcopy(value)
    special = set(value) & {"$ref", "$param", "$binding", "$local", "$concat"}
    if len(special) > 1:
        raise AppPackageError("a symbolic value may have only one operation")
    if "$ref" in special:
        references_in(value)
        return refs.get(value["$ref"], value.get("kind"))
    if special:
        operation = next(iter(special))
        if set(value) != {operation}:
            raise AppPackageError(f"unexpected fields in {operation}")
        key = value[operation]
        if operation == "$local":
            if not instance_id or not isinstance(key, str) or not LOCAL.fullmatch(key):
                raise AppPackageError(
                    "$local requires an instance and a stable local key"
                )
            return f"{instance_id}:{key}"
        if operation in {"$param", "$binding"}:
            source = parameters if operation == "$param" else bindings
            if not isinstance(key, str) or source is None or key not in source:
                raise AppPackageError(f"missing {operation}: {key!r}")
            return deepcopy(source[key])
        if not isinstance(key, list):
            raise AppPackageError("$concat requires a list")
        parts = [
            resolve(
                v,
                refs,
                instance_id=instance_id,
                parameters=parameters,
                bindings=bindings,
            )
            for v in key
        ]
        if any(not isinstance(v, str) for v in parts):
            raise AppPackageError("$concat accepts strings only")
        return "".join(parts)
    if any(k.startswith("$") for k in value):
        raise AppPackageError("unknown assembly value operation")
    return {
        k: resolve(
            v, refs, instance_id=instance_id, parameters=parameters, bindings=bindings
        )
        for k, v in value.items()
    }


def dependency_order(nodes: dict[str, set[str]]) -> list[str]:
    pending = {key: set(deps) for key, deps in nodes.items()}
    for key, deps in pending.items():
        missing = deps - set(nodes)
        if missing:
            raise AppPackageError(f"{key}: unknown dependencies {sorted(missing)}")
    ordered = []
    while pending:
        ready = sorted(key for key, deps in pending.items() if not deps)
        if not ready:
            raise AppPackageError(f"cyclic assembly dependencies: {sorted(pending)}")
        ordered.extend(ready)
        for key in ready:
            del pending[key]
        for deps in pending.values():
            deps.difference_update(ready)
    return ordered
