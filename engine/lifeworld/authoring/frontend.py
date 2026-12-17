"""Package-owned page queries. Templates receive public values, never owners."""

from __future__ import annotations

import json
import re
from copy import deepcopy

from .expressions import check_binding, resolve
from .schema import AuthoringError, validate_schema, validate_value


def validate_pages(package):
    pages = package.ui.get("pages", {})
    if type(pages) is not dict or len(pages) > 32:
        raise AuthoringError(
            "invalid_pages", "ui/pages", "expected at most 32 named pages"
        )
    for name, page in pages.items():
        path = f"ui/pages/{name}"
        if (
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name)
            or type(page) is not dict
            or set(page) != {"template", "parameter_schema", "queries"}
        ):
            raise AuthoringError(
                "invalid_page", path, "declare template, parameter_schema and queries"
            )
        package.client_file(page["template"])
        if not page["template"].endswith(".html") or (
            name == "index" and page["template"] != package.client.entrypoint
        ):
            raise AuthoringError(
                "invalid_template",
                path,
                "index must use client.entrypoint; all pages must use HTML templates",
            )
        validate_schema(page["parameter_schema"], path=path + "/parameter_schema")
        if page["parameter_schema"].get("type") != "object":
            raise AuthoringError(
                "invalid_parameters", path, "parameters must be an object"
            )
        queries = page["queries"]
        if type(queries) is not list or len(queries) > 16:
            raise AuthoringError(
                "invalid_page_queries", path, "expected at most 16 queries"
            )
        seen = set()
        for row in queries:
            if type(row) is not dict or set(row) != {"id", "operation", "arguments"}:
                raise AuthoringError(
                    "invalid_page_query", path, "declare id, operation and arguments"
                )
            identifier = row["id"]
            if (
                type(identifier) is not str
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", identifier)
                or identifier in seen
            ):
                raise AuthoringError(
                    "invalid_page_query", path, "unique query id required"
                )
            seen.add(identifier)
            operation = package.interaction.operation(row["operation"])
            if operation.interaction_kind != "query":
                raise AuthoringError(
                    "page_write_forbidden",
                    path,
                    "page loading may only execute public queries",
                )
            check_binding(
                row["arguments"],
                operation.input_schema,
                {"params": page["parameter_schema"]},
                path=path + "/" + identifier,
            )
    if pages and "index" not in pages:
        raise AuthoringError("missing_entry_page", "ui/pages", "index page required")


def coerce_value(value, schema):
    if type(value) is not str:
        return deepcopy(value)
    kind = schema["type"]
    if kind == "integer":
        return int(value)
    if kind == "number":
        return float(value)
    if kind == "boolean":
        if value.lower() not in {"true", "false", "1", "0", "on", "off"}:
            raise ValueError("invalid boolean form value")
        return value.lower() in {"true", "1", "on"}
    if kind in {"array", "object"}:
        return json.loads(value)
    return value


def page_context(package, page_name, params, protocol):
    pages = package.ui.get("pages", {})
    if not pages:
        if page_name != "index":
            raise KeyError(page_name)
        return package.client.entrypoint, {}
    if page_name not in pages:
        raise KeyError(page_name)
    page = pages[page_name]
    schema = page["parameter_schema"]
    values = {
        key: coerce_value(params[key], spec)
        for key, spec in schema.get("properties", {}).items()
        if key in params
    }
    validate_value(values, schema, path="page/parameters")
    views = {}
    for row in page["queries"]:
        arguments = resolve(row["arguments"], {"params": values})
        result = protocol.query(row["operation"], arguments)
        views[row["id"]] = {
            "result": result,
            "state": "error" if result.get("error") else "ready",
        }
    return page["template"], views
