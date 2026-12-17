"""Resolve the private initial world facts of every explicitly selected person.

Persona fields select model context; they do not grant access to the person's
account. World records remain behind their normal domain authorization. Desktop
files and privileges are not part of this composition.
"""
from copy import deepcopy
from ..apps.package_schema import AppPackageError
from ..world_data.schema import normalize_overlay


def compose_persona_content(principal, packages, replace_persona, *, principal_id):
    result = normalize_overlay(principal, expected_scope="persona")
    seen = {principal_id: deepcopy(result)} if principal is not None else {}
    for package in packages:
        data = package.component("persona", required=True)
        subject = data["persona_id"]
        raw = package.component("world_overlay")
        if raw is None:
            continue
        overlay = normalize_overlay(replace_persona(raw, subject), expected_scope="persona")
        if subject in seen:
            if seen[subject] != overlay:
                raise AppPackageError(f"Persona world facts disagree for {subject}")
            continue
        seen[subject] = overlay
        for operation in overlay["operations"]:
            # Non-user person initial records must be self-owned. This is a
            # content contribution, never a route for patching another person.
            collection = operation["collection"]
            owner_field = {
                "identities": "subject_id", "locations": "entity_ref",
                "payment_accounts": "subject_id", "assets": "owner_ref",
            }.get(collection)
            if owner_field is None or operation["operation"] != "add":
                raise AppPackageError(f"Actor Persona cannot contribute {collection}")
            if operation["data"].get(owner_field) != subject:
                raise AppPackageError(f"Actor Persona world record must belong to {subject}")
            op = deepcopy(operation)
            if not op.get("provenance"):
                op["provenance"] = deepcopy(overlay.get("default_provenance", {}))
            result["operations"].append(op)
        if overlay.get("dynamics"):
            raise AppPackageError("Actor Persona world facts cannot override world dynamics")
    return result
