"""Offline/in-person business transaction declarations (I-18 B).

Pure validation shared by the isolated package worker and the Engine.
"""

from copy import deepcopy

MATERIAL_KINDS = frozenset({"document", "evidence"})
PRESENCE = frozenset({"in_person", "own_device"})
_DECLARATION_FIELDS = {"title", "presence", "materials"}
_MATERIAL_FIELDS = {"key", "label", "kind", "evidence", "missing_reason"}


def validate_declaration(command, value):
    """Validate one App's offline transaction declaration (SDK-side and Engine)."""
    if type(value) is not dict or set(value) != _DECLARATION_FIELDS:
        raise ValueError(f"{command}: offline transaction needs title, presence, materials")
    if type(value["title"]) is not str or not value["title"].strip():
        raise ValueError(f"{command}: offline transaction title is required")
    if value["presence"] not in PRESENCE:
        raise ValueError(f"{command}: presence must be one of {sorted(PRESENCE)}")
    materials = value["materials"]
    if type(materials) is not list or len(materials) > 16:
        raise ValueError(f"{command}: materials must be a list of at most 16")
    keys = set()
    for row in materials:
        if type(row) is not dict or set(row) != _MATERIAL_FIELDS:
            raise ValueError(
                f"{command}: material needs key, label, kind, evidence, missing_reason"
            )
        if type(row["key"]) is not str or not row["key"] or row["key"] in keys:
            raise ValueError(f"{command}: material keys must be unique strings")
        keys.add(row["key"])
        if row["kind"] not in MATERIAL_KINDS:
            raise ValueError(f"{command}: material kind must be document or evidence")
        for field in ("label", "missing_reason"):
            if type(row[field]) is not str or not row[field].strip():
                raise ValueError(f"{command}: material {field} is required")
        evidence = row["evidence"]
        if row["kind"] == "document":
            if evidence is not None:
                raise ValueError(f"{command}: document material has no evidence rule")
        elif (
            type(evidence) is not dict
            or set(evidence) - {"kind", "issuer_ref", "claims"}
            or not {"kind", "issuer_ref"} <= set(evidence)
            or type(evidence.get("claims", {})) is not dict
        ):
            raise ValueError(
                f"{command}: evidence material needs kind, issuer_ref and optional claims"
            )
    return deepcopy(value)
