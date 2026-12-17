"""Portable, closed selectors for Task-owned verification over committed facts.

This module is mirrored into Harbor. It contains no Engine imports or callbacks.
"""

import hashlib
import json
import math
from copy import deepcopy
from datetime import date


class RecordSelectionError(ValueError):
    pass


def digest(value):
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                value,
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    )


def path_parts(path):
    if type(path) is not str or not path:
        raise RecordSelectionError("Field must be a nonempty name or JSON pointer")
    return (
        [x.replace("~1", "/").replace("~0", "~") for x in path[1:].split("/")]
        if path.startswith("/")
        else [path]
    )


def scalar(value):
    return (
        value is None
        or type(value) in {str, bool, int}
        or type(value) is float
        and math.isfinite(value)
    )


DATE_COMPARISONS = frozenset({"date_on_or_before", "date_on_or_after"})


def calendar_date(value):
    """Closed ordering domain: canonical ISO calendar dates, never timestamps."""
    if type(value) is not str or len(value) != 10:
        raise RecordSelectionError("Date comparison requires YYYY-MM-DD strings")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise RecordSelectionError(
            "Invalid calendar date in record comparison"
        ) from error
    if parsed.isoformat() != value:
        raise RecordSelectionError("Date comparison requires canonical YYYY-MM-DD")
    return parsed


def validate_selector(raw):
    if type(raw) is not dict or set(raw) != {
        "source",
        "where",
        "reducer",
        "field",
        "at",
    }:
        raise RecordSelectionError(
            "Record selector requires source, where, reducer, field and at"
        )
    source = raw["source"]
    if type(source) is not dict:
        raise RecordSelectionError("Record source must be an object")
    fields = {
        "package": {"kind", "instance_id", "record_type"},
        "domain": {"kind", "record_type", "query"},
        "events": {"kind", "event_type", "instance_id"},
        "files": {"kind", "owner_id", "app_id"},
        "requirements": {"kind"},
        "requirement_checks": {"kind"},
    }
    if source.get("kind") not in fields or set(source) != fields[source["kind"]]:
        raise RecordSelectionError("Unknown record source or source fields")
    for k, v in source.items():
        if (
            type(v) is not str
            or v != v.strip()
            or not v
            and not (source["kind"] == "events" and k == "instance_id")
        ):
            raise RecordSelectionError("Source identities must be canonical strings")
    if raw["at"] not in {"current", "handoff"} or raw["reducer"] not in {
        "count",
        "exists",
        "none",
        "value",
        "single",
        "list",
        "records",
        "sum",
        "min",
        "max",
    }:
        raise RecordSelectionError("Invalid record phase or reducer")
    if raw["reducer"] == "records":
        columns = raw["field"]
        if (
            type(columns) is not list
            or not 1 <= len(columns) <= 32
            or any(type(column) is not str for column in columns)
            or len(set(columns)) != len(columns)
        ):
            raise RecordSelectionError("records requires 1–32 unique field paths")
        for column in columns:
            path_parts(column)
    elif raw["reducer"] in {"value", "single", "list", "sum", "min", "max"}:
        path_parts(raw["field"])
    elif raw["field"] != "":
        raise RecordSelectionError("Count/exists/none must not select a field")
    if type(raw["where"]) is not dict or len(raw["where"]) > 64:
        raise RecordSelectionError("where must be an object of at most 64 comparisons")
    for path, value in raw["where"].items():
        path_parts(path)
        if scalar(value):
            continue
        if (
            type(value) is dict
            and len(value) == 1
            and next(iter(value)) in DATE_COMPARISONS
        ):
            bound = next(iter(value.values()))
            if type(bound) is dict and set(bound) == {"requirement"}:
                ref = bound["requirement"]
                if (
                    type(ref) is not dict
                    or set(ref) != {"id", "field"}
                    or any(type(v) is not str or not v for v in ref.values())
                ):
                    raise RecordSelectionError(
                        "Date bound requires an exact requirement ID and field"
                    )
            else:
                calendar_date(bound)
            continue
        if type(value) is dict and set(value) == {"one_of"}:
            options = value["one_of"]
            if (
                type(options) is not list
                or not 1 <= len(options) <= 16
                or any(not scalar(option) for option in options)
            ):
                raise RecordSelectionError(
                    "one_of requires 1–16 finite scalar alternatives"
                )
            continue
        if type(value) is dict and set(value) in (
            {"one_of_truth"},
            {"not_one_of_truth"},
        ):
            operator = next(iter(value))
            reference = value[operator]
            if (
                type(reference) is not str
                or not reference
                or reference != reference.strip()
                or len(reference) > 128
            ):
                raise RecordSelectionError(operator + " requires a canonical truth ID")
            continue
        if type(value) is dict and set(value) == {"requirement"}:
            ref = value["requirement"]
            if (
                type(ref) is not dict
                or set(ref) != {"id", "field"}
                or any(type(v) is not str or not v for v in ref.values())
            ):
                raise RecordSelectionError(
                    "requirement reference needs an exact ID and field"
                )
            continue
        if type(value) is dict and set(value) == {"contains_all"}:
            terms = value["contains_all"]
            if (
                type(terms) is not list
                or not 1 <= len(terms) <= 16
                or any(
                    type(term) is not str or not term or len(term) > 1024
                    for term in terms
                )
            ):
                raise RecordSelectionError(
                    "contains_all requires 1–16 nonempty text terms"
                )
            continue
        if (
            type(value) is dict
            and set(value) == {"truth"}
            and type(value["truth"]) is str
            and value["truth"]
        ):
            continue
        if (
            type(value) is not dict
            or set(value) != {"opening"}
            or type(value["opening"]) is not dict
            or set(value["opening"]) != {"step", "pointer"}
        ):
            raise RecordSelectionError(
                "Comparisons accept scalars or an exact opening result reference"
            )
        if type(value["opening"]["step"]) is not str or not value["opening"]["step"]:
            raise RecordSelectionError("Opening result requires a step ID")
        pointer = value["opening"]["pointer"]
        if type(pointer) is not str or pointer and not pointer.startswith("/"):
            raise RecordSelectionError("Opening result requires a JSON pointer")
    return deepcopy(raw)


def read_path(value, path):
    for key in path_parts(path):
        if type(value) is dict:
            if key not in value:
                raise RecordSelectionError("Missing record field: " + path)
            value = value[key]
        elif type(value) is list and key.isdecimal() and int(key) < len(value):
            value = value[int(key)]
        else:
            raise RecordSelectionError("Invalid record field: " + path)
    return value


def selection_order(queries):
    if type(queries) is not dict:
        raise RecordSelectionError("Verification selectors must be an object")
    if len(queries) > 512 or any(
        type(key) is not str or not key or len(key) > 128 for key in queries
    ):
        raise RecordSelectionError("Verification requires at most 512 named selectors")
    result = []
    visiting = set()
    done = set()

    def visit(key):
        if key in done:
            return
        if key in visiting:
            raise RecordSelectionError("Record selector dependency cycle: " + key)
        if key not in queries:
            raise RecordSelectionError("Unknown record selector dependency: " + key)
        validate_selector(queries[key])
        visiting.add(key)
        for value in queries[key]["where"].values():
            if type(value) is dict and "truth" in value:
                visit(value["truth"])
            elif type(value) is dict and (
                "one_of_truth" in value or "not_one_of_truth" in value
            ):
                visit(value.get("one_of_truth", value.get("not_one_of_truth")))
        visiting.remove(key)
        done.add(key)
        result.append(key)

    for key in queries:
        visit(key)
    return result
