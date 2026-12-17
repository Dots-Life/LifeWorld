"""Immutable author-owned requirements and their least-knowledge projections.

The digest binds the instruction, role knowledge and evaluation source before
opening references are resolved. It never grants application authority.
"""

from copy import deepcopy
import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def statement(row):
    def display(value):
        if isinstance(value, list):
            return [display(item) for item in value]
        if isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}\+08:00)?", value
        ):
            date = datetime.fromisoformat(value)
            return f"{date.year}年{date.month}月{date.day}日" + (
                date.strftime("%H:%M") if "T" in value else ""
            )
        return value

    values = {k: display(v) for k, v in row["values"].items()}
    values.update(
        {
            k.removesuffix("_cents") + "_yuan": format(Decimal(v) / 100, "f")
            for k, v in row["values"].items()
            if k.endswith("_cents")
        }
    )
    return row["statement"].format(**values)


def instruction(contract):
    return "\n".join(statement(row) for row in contract["items"])


def projection(contract, actor_id):
    return {
        "digest": digest(contract),
        "items": [
            {
                "id": row["id"],
                "owner": row["owner"],
                "values": deepcopy(row["values"]),
                "statement": statement(row),
            }
            for row in contract["items"]
            if actor_id in row["known_by"]
        ],
    }


def actor_policy_digest(actors):
    sealed = deepcopy(actors)
    rows = [sealed["principal"], *sealed["instances"]]
    for row in rows:
        row["config"]["facts"].pop("requirements", None)
    return digest(sealed)


def validate(contract):
    if not isinstance(contract, dict) or set(contract) != {
        "items",
        "evaluation_sha256",
        "actor_policy_sha256",
    }:
        raise ValueError("requirements must declare items and evaluation_sha256")
    if any(
        not re.fullmatch(r"[0-9a-f]{64}", contract[key])
        for key in ("evaluation_sha256", "actor_policy_sha256")
    ):
        raise ValueError("requirements evaluation digest is invalid")
    if not isinstance(contract["items"], list) or not contract["items"]:
        raise ValueError("requirements must contain explicit business requirements")
    seen = set()
    for row in contract["items"]:
        if set(row) != {
            "id",
            "values",
            "statement",
            "owner",
            "known_by",
            "evidence",
            "change_policy",
            "checks",
        }:
            raise ValueError("invalid requirement fields")
        if not re.fullmatch(r"[a-z][a-z0-9_]+", row["id"]) or row["id"] in seen:
            raise ValueError("requirement IDs must be stable and unique")
        seen.add(row["id"])
        if (
            not isinstance(row["values"], dict)
            or not row["owner"]
            or not row["evidence"]
        ):
            raise ValueError("requirement needs values, owner and business evidence")
        if not isinstance(row["known_by"], list) or not row["known_by"]:
            raise ValueError("requirement knowledge scope must be explicit")
        if len(row["id"]) > 45 or row["owner"] not in row["known_by"]:
            raise ValueError(
                "requirement must have a short ID and be known to its owner"
            )
        from ..actors.requirements import validate_change_policy
        from ..verifier.requirement_checks import validate_check

        validate_change_policy(row["change_policy"], row["values"])
        if not isinstance(row["checks"], list):
            raise ValueError("requirement checks must be an explicit list")
        check_ids = set()
        for check in row["checks"]:
            validate_check(check, row["values"])
            if check["id"] in check_ids:
                raise ValueError("duplicate requirement check")
            check_ids.add(check["id"])
        statement(row)
    return contract


def validate_bindings(contract, *, text, evaluation, actors):
    validate(contract)
    if text.strip() != instruction(contract):
        raise ValueError("instruction differs from the author-owned requirements")
    if digest(evaluation) != contract["evaluation_sha256"]:
        raise ValueError("evaluation differs from the sealed requirements")
    if actor_policy_digest(actors) != contract["actor_policy_sha256"]:
        raise ValueError("Actor role policy differs from the sealed requirements")
    principal = actors["principal"]
    principal_id = principal["config"]["authority"]["subject_scope"][0]
    for actor_id, row in [
        (principal_id, principal),
        *[(r["actor_id"], r) for r in actors["instances"]],
    ]:
        config = row["config"]
        if config["facts"].get("requirements") != projection(contract, actor_id):
            raise ValueError("Actor requirement projection missing or stale")
        scenario = config["scenario"]
        if "facts" not in scenario["context"]["required_sources"]:
            raise ValueError("Actor requirement knowledge boundary is missing")
    if any(principal_id not in row["known_by"] for row in contract["items"]):
        raise ValueError("principal must know the complete initial delegation")
