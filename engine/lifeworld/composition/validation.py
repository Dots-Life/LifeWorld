"""Validate exported instance references against their installed owners."""

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.world_data.materializer import has_declared_reference
from .values import References


def validate_assembly(world, assembly):
    refs = References.from_lock(assembly["references"])
    instances = {item["id"] for item in assembly["instances"]}
    for key, symbol in refs.symbols.items():
        if symbol.kind == "instance":
            valid = symbol.value in instances
        elif symbol.kind in world.references.resolvers:
            valid = world.references.resolvers[symbol.kind](symbol.value)
        else:
            try:
                valid = has_declared_reference(world, symbol.kind, symbol.value)
            except (KeyError, TypeError, ValueError):
                valid = False
        if not valid:
            raise AppPackageError(
                f"{key}: exported {symbol.kind} reference has no installed owner: {symbol.value!r}"
            )
    # Relationships are represented by the authoritative organization records,
    # not by an independent graph that can disagree with those records.
    for item in assembly["instances"]:
        if item["configuration"].get("relations"):
            raise AppPackageError(
                "instance relationships belong in organization records (parent_ref/operator_ref/brand_ref)"
            )
