"""Engine-owned record queries. Package handlers cannot supply verification values."""

from copy import deepcopy

from .record_contract import (
    DATE_COMPARISONS,
    RecordSelectionError,
    calendar_date,
    digest,
    path_parts,
    read_path,
    scalar,
    selection_order,
    validate_selector,
)


def _schema_field(schema, path):
    for name in path_parts(path):
        if schema.get("type") == "object" and name in schema.get("properties", {}):
            schema = schema["properties"][name]
        elif (
            schema.get("type") == "array"
            and name.isascii()
            and name.isdecimal()
            and (name == "0" or not name.startswith("0"))
            and ("maxItems" not in schema or int(name) < schema["maxItems"])
            and isinstance(schema.get("items"), dict)
        ):
            schema = schema["items"]
        else:
            raise RecordSelectionError("Selector names an undeclared field: " + path)
    return schema


def source_rows(world, source, actor, *, lazy_files=False):
    kind = source["kind"]
    if kind in {"requirements", "requirement_checks"}:
        from ..actors.requirements import committed_requirements
        from .requirement_checks import project_checks

        requirements = committed_requirements(world.actor_runtime)
        if kind == "requirements":
            rows = [
                {
                    "requirement_id": name,
                    "owner": row["contract"]["owner"],
                    "field": field,
                    "value": deepcopy(value),
                    "revision": row["revision"],
                }
                for name, row in requirements.items()
                for field, value in row["values"].items()
                if scalar(value)
            ]
            fields = ["requirement_id", "owner", "field", "value", "revision"]
        else:
            rows = [
                r
                for row in requirements.values()
                for r in project_checks(world, row, actor)
            ]
            fields = ["requirement_id", "check_id", "kind", "passed"]
        return (
            rows,
            {"type": "object", "properties": {f: {"type": "scalar"} for f in fields}},
            "controller:actors",
        )
    if kind == "files":
        store = world.ctx.documents
        if store is None:
            raise RecordSelectionError("File storage is not configured")
        from lifeworld.apps.document_evidence import DocumentEvidenceUnavailable

        try:
            method = store.evidence_metadata if lazy_files else store.evidence_records
            rows = method(owner_id=source["owner_id"], app_id=source["app_id"])
        except DocumentEvidenceUnavailable as exc:
            raise RecordSelectionError("File evidence extraction unavailable: " + str(exc)) from exc
        except (KeyError, PermissionError, OSError, ValueError) as exc:
            raise RecordSelectionError(
                "File evidence does not match stored bytes"
            ) from exc
        schema = dict(
            type="object",
            properties={
                **{
                    key: dict(type="string")
                    for key in [
                        "document_id",
                        "owner_id",
                        "app_id",
                        "display_name",
                        "mime",
                        "digest",
                        "uploaded_at",
                        "content_text",
                        "extraction_status",
                        "extraction_format",
                        "extraction_detail",
                        "visual_media",
                    ]
                },
                "size": dict(type="integer"),
                "text_chars": dict(type="integer"),
                "content_truncated": dict(type="boolean"),
            },
        )
        return rows, schema, "files:" + source["owner_id"] + ":" + source["app_id"]
    if kind == "package":
        if not world.ctx.has_system("plugins"):
            raise RecordSelectionError(
                "Verification references an uninstalled package instance: "
                + source["instance_id"]
            )
        instance = world.get_system("plugins").instances.get(source["instance_id"])
        if instance is None or source["record_type"] not in instance.record_schemas:
            raise RecordSelectionError(
                "Unknown package instance or record: " + str(source)
            )
        schema = instance.record_schemas[source["record_type"]]
        from lifeworld.plugins.record_commits import validate_committed

        try:
            validate_committed(instance, record_type=source["record_type"])
        except ValueError as exc:
            raise RecordSelectionError(str(exc)) from exc
        rows = [
            dict(row["data"])
            for _, row in sorted(
                instance.state["records"].get(source["record_type"], {}).items()
            )
        ]
        return rows, schema, "package:" + instance.instance_id
    if kind == "domain":
        record = world.business_truth.require(source["record_type"])
        projection = next(
            (p for p in record.projections if p.query == source["query"]), None
        )
        if projection is None:
            raise RecordSelectionError(
                "Query is not an owner-declared business projection"
            )
        from lifeworld.authoring.contracts import public_resource_ref

        result = world.kernel.query_truth(
            source["query"], {}, actor, public_resource_ref(source["query"], {}, actor)
        )
        if projection.result_path == "$":
            rows = [result]
        else:
            key = projection.result_path.removesuffix("[]")
            rows = result.get(key)
        if type(rows) is not list or any(type(row) is not dict for row in rows):
            raise RecordSelectionError("Owner returned an invalid record collection")
        if rows:
            rows = [
                {
                    **row,
                    **{
                        field.name: None
                        for field in record.field_contracts
                        if field.optional and field.name not in row
                    },
                }
                for row in rows
            ]
            sample = (
                rows[0]
                if projection.result_path == "$"
                else {**result, projection.result_path.removesuffix("[]"): rows}
            )
            world.business_truth.validate_projection_sample(
                source["record_type"], source["query"], sample
            )
        # Domain ownership and available fields come from the installed System.
        schema = {
            "type": "object",
            "properties": {p: {"type": "scalar"} for p in projection.fields},
        }
        return rows, schema, world.business_truth.owner_ref(source["record_type"])
    contract = world.bus.contracts.get(source["event_type"])
    if contract is None:
        raise RecordSelectionError("Unknown event type")
    instance_id = source["instance_id"]
    if instance_id:
        if not world.ctx.has_system("plugins"):
            raise RecordSelectionError(
                "Verification references an uninstalled event publisher: " + instance_id
            )
        instance = world.get_system("plugins").instances.get(instance_id)
        if instance is None or source["event_type"] not in instance.event_schemas:
            raise RecordSelectionError("Event publisher does not own this event")
        payload_schema = instance.event_schemas[source["event_type"]]
    else:
        # Package events always require the publishing instance to be explicit.
        if "plugins" in contract.producer_systems:
            raise RecordSelectionError(
                "Package event verification requires an exact instance"
            )
        payload_schema = {
            "type": "object",
            "properties": {
                k: {"type": "scalar"} for k in contract.payload_schema.properties
            },
        }
    rows = [
        row
        for row in world.kernel.event_store.events()
        if row["type"] == source["event_type"]
        and (
            not instance_id
            or row.get("source") == "system:plugins"
            and row.get("aggregate_ref") == "plugin:" + instance_id
        )
    ]
    schema = {
        "type": "object",
        "properties": {
            "payload": payload_schema,
            **{
                k: {"type": "scalar"}
                for k in [
                    "event_id",
                    "at_sec",
                    "commit_seq",
                    "correlation_id",
                    "causation_id",
                    "source",
                    "aggregate_ref",
                ]
            },
        },
    }
    return (
        rows,
        schema,
        "package:" + instance_id if instance_id else "event:" + source["event_type"],
    )


def _expected(world, value, values):
    if scalar(value):
        return value
    if len(value) == 1 and next(iter(value)) in DATE_COMPARISONS:
        operator, bound = next(iter(value.items()))
        resolved = _expected(world, bound, values)
        calendar_date(resolved)
        return {operator: resolved}
    if "requirement" in value:
        from ..actors.requirements import committed_requirements

        ref = value["requirement"]
        row = committed_requirements(world.actor_runtime).get(ref["id"])
        if row is None or ref["field"] not in row["values"]:
            raise RecordSelectionError("effective requirement reference is unavailable")
        result = row["values"][ref["field"]]
        if not scalar(result):
            raise RecordSelectionError(
                "requirement comparison must resolve to a scalar"
            )
        return deepcopy(result)
    if "one_of_truth" in value or "not_one_of_truth" in value:
        operator = "one_of_truth" if "one_of_truth" in value else "not_one_of_truth"
        reference = value[operator]
        if reference not in values:
            raise RecordSelectionError("Record set dependency is unavailable: " + reference)
        if type(values[reference]) is not dict or "value" not in values[reference]:
            raise RecordSelectionError("Record set dependency value is unavailable: " + reference)
        result = values[reference]["value"]
        if type(result) is not list or len(result) > 128 or any(not scalar(item) for item in result):
            raise RecordSelectionError(operator + " requires at most 128 finite scalars")
        return {"one_of" if operator == "one_of_truth" else "not_one_of": deepcopy(result)}
    if "contains_all" in value or "one_of" in value:
        return deepcopy(value)
    if "truth" in value:
        if value["truth"] not in values:
            raise RecordSelectionError("Record join dependency is unavailable")
        return values[value["truth"]]["value"]
    ref = value["opening"]
    receipt = world.opening_receipt or {}
    row = next((x for x in receipt.get("calls", []) if x["step"] == ref["step"]), None)
    if row is None:
        raise RecordSelectionError("Opening result is unavailable: " + ref["step"])
    result = (
        read_path(row["result"], ref["pointer"]) if ref["pointer"] else row["result"]
    )
    if not scalar(result):
        raise RecordSelectionError("Opening comparison must resolve to a scalar")
    return result


def _column(row, path):
    try:
        return read_path(row, path)
    except RecordSelectionError:
        return None


def _matches(actual, expected):
    if (
        isinstance(expected, dict)
        and len(expected) == 1
        and next(iter(expected)) in DATE_COMPARISONS
    ):
        operator, bound = next(iter(expected.items()))
        left, right = calendar_date(actual), calendar_date(bound)
        return left <= right if operator == "date_on_or_before" else left >= right
    if isinstance(expected, dict) and "not_one_of" in expected:
        return not any(_matches(actual, option) for option in expected["not_one_of"])
    if isinstance(expected, dict) and "one_of" in expected:
        return any(_matches(actual, option) for option in expected["one_of"])
    if isinstance(expected, dict) and "contains_all" in expected:
        return isinstance(actual, str) and all(
            term in actual for term in expected["contains_all"]
        )
    return actual == expected and (
        type(actual) is type(expected)
        or type(actual) in {int, float}
        and type(expected) in {int, float}
    )


def project_one(world, raw, actor, values=None):
    world.kernel.ensure_healthy()
    spec = validate_selector(raw)
    rows, schema, owner = source_rows(world, spec["source"], actor, lazy_files=True)
    source_count = len(rows)
    comparisons = {}
    for key, value in spec["where"].items():
        _schema_field(schema, key)
        comparisons[key] = _expected(world, value, values or {})
    if spec["reducer"] == "records":
        for column in spec["field"]:
            _schema_field(schema, column)
    elif spec["field"]:
        _schema_field(schema, spec["field"])
    if spec["source"]["kind"] == "files":
        if "visual_media" in comparisons:
            raise RecordSelectionError("visual_media is an explicitly selected evidence field, not a filter")
        metadata = {"document_id", "owner_id", "app_id", "display_name", "mime", "size", "digest", "uploaded_at"}
        selected_ids = {
            row["document_id"] for row in rows
            if all(_matches(_column(row, key), value) for key, value in comparisons.items() if key in metadata)
        }
        from ..apps.document_evidence import DocumentEvidenceUnavailable
        requested = spec["field"] if isinstance(spec["field"], list) else [spec["field"]]
        metadata_only = (all(not field or field in metadata for field in requested)
                         and all(field in metadata for field in comparisons))
        try:
            if metadata_only:
                rows = [row for row in rows if row["document_id"] in selected_ids]
                # A metadata-only selector skips parsing/rendering, but its
                # digest still attests to the actual committed backing bytes.
                for row in rows:
                    world.ctx.documents.read(row["document_id"],
                        owner_id=spec["source"]["owner_id"], app_id=spec["source"]["app_id"])
            else:
                rows = world.ctx.documents.evidence_records(
                    owner_id=spec["source"]["owner_id"], app_id=spec["source"]["app_id"],
                    document_ids=selected_ids,
                )
        except DocumentEvidenceUnavailable as error:
            raise RecordSelectionError("File evidence extraction unavailable: " + str(error)) from error
        except (KeyError, PermissionError, OSError, ValueError) as error:
            raise RecordSelectionError("File evidence does not match stored bytes") from error
    rows = [
        r
        for r in rows
        if all(_matches(_column(r, key), value) for key, value in comparisons.items())
    ]
    fields = spec["field"] if isinstance(spec["field"], list) else [spec["field"]]
    if spec["source"]["kind"] == "files" and any(name in {"visual_media", "/visual_media"} for name in fields):
        if (not isinstance(spec["field"], list) or spec["reducer"] != "records"
                or not {"document_id", "digest"}.issubset(fields)):
            raise RecordSelectionError("visual_media requires records with document_id and digest fields")
        import json

        from ..apps.document_media import MAX_MEDIA_BYTES, MAX_MEDIA_ITEMS
        used_bytes = used_items = visual_documents = 0
        for row in rows:
            needs_visual = (row["extraction_format"] in {"pdf", "image"}
                            or row["extraction_status"] not in {"extracted", "empty"}
                            or row.get("content_truncated"))
            if needs_visual and visual_documents >= MAX_MEDIA_ITEMS:
                bundle = {
                    "schema_id": "lifeworld.file-visual-evidence.v1",
                    "document_id": row["document_id"],
                    "document_digest": row["digest"],
                    "owner_id": row["owner_id"],
                    "app_id": row["app_id"],
                    "status": "unavailable",
                    "detail": "selected_visual_document_limit",
                    "images": [],
                    "renderer": "",
                }
            else:
                if needs_visual:visual_documents += 1
                bundle = world.ctx.documents.visual_evidence(
                    row["document_id"], owner_id=spec["source"]["owner_id"], app_id=spec["source"]["app_id"], extracted=row)
            size = sum(len(image["data_url"].split(",",1)[1])*3//4 for image in bundle["images"])
            if used_bytes+size > MAX_MEDIA_BYTES or used_items+len(bundle["images"]) > MAX_MEDIA_ITEMS:
                bundle.update(status="unavailable", detail="selected_visual_total_limit", images=[])
            else:
                used_bytes += size;used_items += len(bundle["images"])
            row["visual_media"] = json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))
    reducer = spec["reducer"]
    if reducer == "count":
        value = len(rows)
    elif reducer == "exists":
        value = bool(rows)
    elif reducer == "none":
        value = not rows
    elif reducer == "records":
        value = [
            {column: _column(row, column) for column in spec["field"]} for row in rows
        ]
        if any(not scalar(cell) for row in value for cell in row.values()):
            raise RecordSelectionError("records must select declared scalar fields")
    elif reducer == "list":
        value = [_column(row, spec["field"]) for row in rows]
        if any(not scalar(item) for item in value):
            raise RecordSelectionError("list must select scalar fields in source order")
    elif reducer in {"value", "single"}:
        if reducer == "value" and len(rows) > 1:
            raise RecordSelectionError("value requires at most one matching record")
        # A Task may explicitly require exactly one business record while
        # multiple records remain a legitimate, unsuccessful world outcome.
        # Never choose an arbitrary row or make malformed fields acceptable.
        if any(not scalar(_column(row, spec["field"])) for row in rows):
            raise RecordSelectionError(f"{reducer} must select a scalar field")
        value = _column(rows[0], spec["field"]) if len(rows) == 1 else None
    else:
        values = [_column(row, spec["field"]) for row in rows]
        if any(type(v) not in {int, float} or not scalar(v) for v in values):
            raise RecordSelectionError("Numeric reducer requires finite numbers")
        value = (
            sum(values)
            if reducer == "sum"
            else (min(values) if reducer == "min" else max(values))
            if values
            else None
        )
    selected_values = []
    selected_values_truncated = bool(spec["field"] and len(rows) > 5)
    if spec["field"]:
        for row in rows[:5]:
            selected = (
                {column: _column(row, column) for column in spec["field"]}
                if reducer == "records"
                else _column(row, spec["field"])
            )
            if isinstance(selected, dict):
                selected = {
                    key: item[:512] + "…"
                    if isinstance(item, str) and len(item) > 512
                    else item
                    for key, item in selected.items()
                }
                if selected != {
                    column: _column(row, column) for column in spec["field"]
                }:
                    selected_values_truncated = True
            if isinstance(selected, str) and len(selected) > 512:
                selected = selected[:512] + "…"
                selected_values_truncated = True
            selected_values.append(selected)
    cut = {
        "world_sec": world.clock.seconds(),
        "event_store_position": world.kernel.event_store.position,
    }
    return {
        "value": value,
        "selector_digest": digest(spec),
        "provenance": {
            "owner_ref": owner,
            "source": deepcopy(spec["source"]),
            "matched_count": len(rows),
            "source_count": source_count,
            "resolved_where": deepcopy(comparisons),
            "reducer": spec["reducer"],
            "field": spec["field"],
            "at": spec["at"],
            "selection_status": "ambiguous"
            if reducer == "single" and len(rows) > 1
            else "source_empty"
            if not source_count
            else "no_match"
            if not rows
            else "matched",
            "selected_values": selected_values,
            "selected_values_truncated": selected_values_truncated,
            "records_digest": digest(rows),
            "schema_digest": digest(schema),
            "cut": cut,
            "taint": ["world"],
        },
    }


def capture_handoff(world, queries, actor):
    with world.kernel._write_lock:
        values = {}
        for key in selection_order(queries):
            values[key] = project_one(world, queries[key], actor, values)
        world.verification_baseline = {
            key: values[key] for key in queries if queries[key]["at"] == "handoff"
        }


def project_record_truths(world, queries, actor, task_id):
    world.kernel.ensure_healthy()
    with world.kernel._write_lock:
        values = {}
        for key in selection_order(queries):
            query = queries[key]
            if query["at"] == "handoff":
                if key not in world.verification_baseline:
                    raise RecordSelectionError("Missing verified handoff baseline")
                item = deepcopy(world.verification_baseline[key])
                if item["selector_digest"] != digest(query):
                    raise RecordSelectionError(
                        "Handoff baseline belongs to another selector"
                    )
            else:
                item = project_one(world, query, actor, values)
            values[key] = item
        return {
            "schema_id": "lifeworld.record-truth-projection",
            "task_id": task_id,
            "selection_digest": digest(queries),
            "values": values,
        }


def verification_catalog(world):
    """Describe available facts without disclosing any resident record values."""
    from dataclasses import asdict

    from lifeworld.authoring.contracts import capabilities

    from .package_records import package_record_catalog

    operations = capabilities()
    domains = []
    for name, record in sorted(world.business_truth.records.items()):
        queries = []
        for projection in record.projections:
            contract = operations.get(projection.query)
            if contract is not None and contract.input_schema.get("required"):
                continue
            queries.append(
                {"query": projection.query, "result_path": projection.result_path}
            )
        if queries:
            domains.append(
                {
                    "record_type": name,
                    "owner_ref": world.business_truth.owner_ref(name),
                    "fields": [asdict(field) for field in record.field_contracts],
                    "queries": queries,
                }
            )
    return {
        "schema_id": "lifeworld.verification-catalog",
        "domains": domains,
        "packages": package_record_catalog(world),
        "event_routes": world.get_system("plugins").event_route_report()
        if world.ctx.has_system("plugins")
        else [],
    }
