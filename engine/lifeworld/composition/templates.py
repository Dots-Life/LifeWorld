"""Expand pinned content templates into scoped instance contributions."""

from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass, field as dataclass_field
import json
from pathlib import Path

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.authoring.schema import validate_schema, validate_value
from lifeworld.core.events import ENGINE_VERSION
from .values import References, digest, name, resolve

SCHEMA = "lifeworld.instance-templates"
EMPTY_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}
BODY_FIELDS = {
    "records",
    "exports",
    "binding",
    "data_views",
    "initial_facts",
    "subject_facts",
    "actor_roles",
    "processes",
}


def _merge(left, right, path=""):
    if not isinstance(left, dict) or not isinstance(right, dict):
        if isinstance(left, list) and left != right:
            raise AppPackageError(
                f"{path}: collections require an explicit template patch"
            )
        return deepcopy(right)
    result = deepcopy(left)
    for key, value in right.items():
        result[key] = (
            _merge(result[key], value, path + "/" + key)
            if key in result
            else deepcopy(value)
        )
    return result


def _patch(value, operations):
    result = deepcopy(value)
    if not isinstance(operations, list):
        raise AppPackageError("template patches must be a list")
    for operation in operations:
        if not isinstance(operation, dict) or operation.get("op") not in {
            "add",
            "replace",
            "remove",
        }:
            raise AppPackageError("template patch requires add, replace or remove")
        op = operation["op"]
        if set(operation) != (
            {"op", "path"} if op == "remove" else {"op", "path", "value"}
        ):
            raise AppPackageError("invalid template patch fields")
        path = operation["path"]
        if not isinstance(path, str) or not path.startswith("/") or path == "/":
            raise AppPackageError("template patch requires a nonempty JSON pointer")
        parts = [p.replace("~1", "/").replace("~0", "~") for p in path[1:].split("/")]
        target = result
        for part in parts[:-1]:
            if not isinstance(target, dict) or part not in target:
                raise AppPackageError("template patch target is missing: " + path)
            target = target[part]
        if not isinstance(target, dict):
            raise AppPackageError(
                "template collections are addressed by stable keys, not array positions"
            )
        key = parts[-1]
        if (op == "add" and key in target) or (op != "add" and key not in target):
            raise AppPackageError("template patch existence conflict: " + path)
        if op == "remove":
            del target[key]
        else:
            target[key] = deepcopy(operation["value"])
    return result


def _schema(parent, child, label):
    result = deepcopy(parent)
    if child is None:
        return result
    validate_schema(child, path=label)
    if child.get("type") != "object" or child.get("additionalProperties") is not False:
        raise AppPackageError(
            label + ": instance parameter schemas must be closed objects"
        )
    for key, definition in child.get("properties", {}).items():
        if key in result["properties"] and definition != result["properties"][key]:
            raise AppPackageError(
                label
                + ": a derived template cannot change an inherited parameter contract"
            )
        result["properties"][key] = deepcopy(definition)
    result["required"] = sorted(
        set(result["required"]) | set(child.get("required", []))
    )
    return result


def load_template(package, template_name, stack=()):
    key = (package.reference, template_name)
    if key in stack:
        raise AppPackageError("cyclic template inheritance: " + repr((*stack, key)))
    descriptor = json.loads((package.root / "worldengine.json").read_text())
    relative = descriptor.get("templates")
    if not isinstance(relative, str) or Path(relative).is_absolute():
        raise AppPackageError(package.reference + ": no instance templates declared")
    path = (package.root / relative).resolve()
    if not path.is_relative_to(package.root.resolve()) or not path.is_file():
        raise AppPackageError("instance template file must be package-owned")
    value = json.loads(path.read_text())
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_id", "engine_version", "templates"}
        or value["schema_id"] != SCHEMA
        or value["engine_version"] != ENGINE_VERSION
        or type(value["templates"]) is not dict
    ):
        raise AppPackageError("instance templates must use the current closed contract")
    if template_name not in value["templates"]:
        raise AppPackageError(f"unknown template {package.reference}#{template_name}")
    row = value["templates"][template_name]
    if not isinstance(row, dict) or set(row) - {
        "extends",
        "parameters",
        "bindings",
        "defaults",
        "body",
        "patches",
    }:
        raise AppPackageError("invalid template fields")
    result = dict(
        parameters=deepcopy(EMPTY_SCHEMA),
        bindings=deepcopy(EMPTY_SCHEMA),
        defaults={},
        body={},
        lineage=[],
    )
    parent_body = None
    if "extends" in row:
        parent = row["extends"]
        if isinstance(parent, str):
            base, parent_name = package, parent
        elif isinstance(parent, dict) and set(parent) == {"ref", "template"}:
            from lifeworld.task_package.content_packages import resolve_content_package

            if package.kind == "component":
                from .components import resolve_component_package

                base = resolve_component_package(parent["ref"])
            else:
                base = resolve_content_package(
                    parent["ref"], expected_kind="organization"
                )
            parent_name = parent["template"]
        else:
            raise AppPackageError(
                "template extends must name one pinned parent template"
            )
        result = load_template(base, parent_name, (*stack, key))
        parent_body = deepcopy(result["body"])
    for label in ("parameters", "bindings"):
        result[label] = _schema(result[label], row.get(label), label)
    for label in ("defaults", "body"):
        if type(row.get(label, {})) is not dict:
            raise AppPackageError("template " + label + " must be an object")
        result[label] = _merge(result[label], row.get(label, {}), label)
    result["body"] = _patch(result["body"], row.get("patches", []))
    if parent_body is not None:
        _validate_derivation_authority(parent_body, result["body"])
    if set(result["body"]) - BODY_FIELDS:
        raise AppPackageError("unsupported instance contribution")
    result["lineage"].append(
        dict(
            ref=package.reference,
            template=template_name,
            source_digest=package.content_digest,
            definition_digest=digest(row),
        )
    )
    return result


@dataclass(frozen=True)
class InstancePackage:
    """A source package and its resolved data; source files are never edited."""

    source: object
    instance_id: str
    manifest: dict
    components: dict
    configuration: dict
    lineage: list
    exports: dict = dataclass_field(default_factory=dict)
    # {parameter name: value} for parameters whose template schema declares
    # clock_basis=world_origin; checked against the World clock at compile.
    clock_origins: dict = dataclass_field(default_factory=dict)

    @property
    def root(self):
        return self.source.root

    @property
    def reference(self):
        return self.source.reference

    @property
    def package_id(self):
        return self.source.package_id

    @property
    def version(self):
        return self.source.version

    @property
    def content_digest(self):
        return self.source.content_digest

    def component(self, field, *, required=False):
        if field in self.components:
            return deepcopy(self.components[field])
        return self.source.component(field, required=required)

    def lock_dict(self):
        return {
            **self.source.lock_dict(),
            "instance_id": self.instance_id,
            "configuration_digest": digest(self.configuration),
            "templates": deepcopy(self.lineage),
        }


def expand_instances(rows, *, references=None, kind="organization"):
    from lifeworld.task_package.content_packages import resolve_content_package

    refs = references or References()
    pending, plain, owners = {}, [], {}
    if type(rows) is not list:
        raise AppPackageError(f"{kind} installations must be a list")
    for row in rows:
        if (
            type(row) is not dict
            or set(row)
            - (
                {"ref", "instance_id", "template", "parameters", "bindings"}
                | ({"owner"} if kind == "component" else set())
            )
            or "ref" not in row
        ):
            raise AppPackageError("organization installation has invalid fields")
        if kind == "component":
            from .components import resolve_component_package, validate_owner

            package = resolve_component_package(row["ref"])
            owners[row.get("instance_id")] = validate_owner(row.get("owner"))
        else:
            package = resolve_content_package(row["ref"], expected_kind="organization")
        if "template" not in row:
            if kind == "component" or set(row) != {"ref"}:
                raise AppPackageError(
                    "parameterized organization installation requires template and instance_id"
                )
            plain.append(package)
            continue
        instance_id = name(row.get("instance_id"), "organization instance")
        if instance_id in pending:
            raise AppPackageError("duplicate organization instance: " + instance_id)
        definition = load_template(package, row["template"])
        if kind == "component" and set(definition["body"]) - {
            "binding",
            "data_views",
            "initial_facts",
            "exports",
        }:
            raise AppPackageError(
                "components contribute private state and services, not organization world records"
            )
        raw_parameters = _merge(definition["defaults"], row.get("parameters", {}))
        raw_bindings = row.get("bindings", {})
        if type(raw_parameters) is not dict or type(raw_bindings) is not dict:
            raise AppPackageError("instance parameters/bindings must be objects")
        pending[instance_id] = (package, definition, raw_parameters, raw_bindings)
        refs.add("instances." + instance_id, "instance", instance_id, owner=instance_id)
    # Declare local exports before resolving relations, allowing headquarters to
    # reference its sites and those sites to reference the headquarters.
    todo = {
        (instance, key): value
        for instance, (_, definition, _, _) in pending.items()
        for key, value in definition["body"].get("exports", {}).items()
    }
    while todo:
        progress = []
        for (instance, key), declaration in sorted(todo.items()):
            if (
                type(declaration) is not dict
                or set(declaration) != {"kind", "value"}
                or not isinstance(declaration["kind"], str)
            ):
                raise AppPackageError("instance exports require kind and value")
            _, _, parameters, bindings = pending[instance]
            try:
                params = resolve(parameters, refs)
                bound = resolve(bindings, refs)
                value = resolve(
                    declaration["value"],
                    refs,
                    instance_id=instance,
                    parameters=params,
                    bindings=bound,
                )
            except AppPackageError as exc:
                if "unknown assembly reference:" in str(exc):
                    # A local export need not wait for unrelated binding ports.
                    try:
                        value = resolve(
                            declaration["value"],
                            refs,
                            instance_id=instance,
                            parameters=parameters,
                            bindings=bindings,
                        )
                    except AppPackageError:
                        continue
                    if isinstance(value, (dict, list)):
                        continue
                else:
                    raise
            refs.add(
                f"instances.{instance}.{key}",
                declaration["kind"],
                value,
                owner=instance,
            )
            progress.append((instance, key))
        if not progress:
            raise AppPackageError(
                "missing or cyclic instance exports: " + repr(sorted(todo))
            )
        for key in progress:
            del todo[key]
    instances = []
    for instance, (package, definition, parameters, bindings) in sorted(
        pending.items()
    ):
        parameters, bindings = resolve(parameters, refs), resolve(bindings, refs)
        validate_value(
            parameters, definition["parameters"], path=instance + "/parameters"
        )
        clock_origins = {
            key: parameters[key]
            for key, field in definition["parameters"].get("properties", {}).items()
            if field.get("clock_basis") == "world_origin" and key in parameters
        }
        validate_value(bindings, definition["bindings"], path=instance + "/bindings")
        body = resolve(
            definition["body"],
            refs,
            instance_id=instance,
            parameters=parameters,
            bindings=bindings,
        )
        if kind == "component":
            body["component_owner"] = resolve(owners[instance], refs)
            instances.append(
                InstancePackage(
                    package,
                    instance,
                    deepcopy(package.manifest),
                    {},
                    body,
                    definition["lineage"],
                    body.get("exports", {}),
                    clock_origins,
                )
            )
            continue
        operations = []
        records = body.get("records", {})
        if type(records) is not dict:
            raise AppPackageError("instance records must be keyed collections")
        for collection, rows in sorted(records.items()):
            if type(rows) is not dict:
                raise AppPackageError("instance records require stable local keys")
            for key, record in sorted(rows.items()):
                if type(record) is not dict:
                    raise AppPackageError("instance record must be an object")
                operations.append(
                    dict(operation="add", collection=collection, data=record)
                )
        overlay = dict(
            engine_version=ENGINE_VERSION,
            schema_id="lifeworld.world-overlay",
            overlay_id=f"organization:{instance}@{package.version}",
            scope="organization",
            default_provenance=dict(
                source_id=package.reference,
                data_mode="synthetic",
                confidence=1.0,
                method="instance-template",
            ),
            operations=operations,
        )
        manifest = deepcopy(package.manifest)
        for field in ("data_views", "actor_roles"):
            if field in body:
                manifest[field] = deepcopy(body[field])
        components = {"world_overlay": overlay}
        if "subject_facts" in body:
            from lifeworld.plugins.initialization import fact_definitions

            declarations = body["subject_facts"]
            if not isinstance(declarations, list):
                raise AppPackageError("subject_facts must list subjects and their facts")
            facts = deepcopy(package.component("initial_facts") or {})
            for declaration in declarations:
                if (not isinstance(declaration, dict)
                        or set(declaration) != {"subject_ref", "facts"}
                        or not isinstance(declaration["subject_ref"], str)
                        or not declaration["subject_ref"]):
                    raise AppPackageError("subject_facts requires subject_ref and facts")
                subject = declaration["subject_ref"]
                if subject in facts:
                    raise AppPackageError("duplicate initial fact subject: " + subject)
                try:
                    facts[subject] = fact_definitions(declaration["facts"])
                except ValueError as exc:
                    raise AppPackageError(str(exc)) from exc
            components["initial_facts"] = facts
        if "processes" in body:
            components["processes"] = body["processes"]
        instances.append(
            InstancePackage(
                package,
                instance,
                manifest,
                components,
                body,
                definition["lineage"],
                body.get("exports", {}),
                clock_origins,
            )
        )
    return tuple([*plain, *instances]), refs


def _validate_derivation_authority(parent, child):
    """A variant may narrow its parent's published access, never add authority."""
    import fnmatch

    old, new = parent.get("binding", {}), child.get("binding", {})
    parent_resources, resources = old.get("resources", {}), new.get("resources", {})
    for operation, scopes in resources.items():
        if operation not in parent_resources:
            raise AppPackageError(
                "derived template adds operation authority: " + operation
            )
        for scope in scopes:
            allowed = any(
                scope == ceiling
                or ceiling == "*"
                or (
                    isinstance(scope, str)
                    and isinstance(ceiling, str)
                    and not any(mark in scope for mark in "*?[")
                    and fnmatch.fnmatchcase(scope, ceiling)
                )
                for ceiling in parent_resources[operation]
            )
            if not allowed:
                raise AppPackageError(
                    "derived template expands resource authority: " + operation
                )
    for field in ("actor_delegation",):
        if new.get(field) and new.get(field) != old.get(field):
            raise AppPackageError(
                "derived template changes privileged identity: " + field
            )
    privileged = {
        "act_for_holder",
        "read_other_holders",
        "issue",
        "register",
        "manage_policy",
        "read_queue",
    }
    for key, value in new.get("constraints", {}).items():
        ceiling = old.get("constraints", {}).get(key)
        if key in privileged and value is True and ceiling is not True:
            raise AppPackageError("derived template adds privilege: " + key)
    for key, ceiling in old.get("constraints", {}).items():
        value = new.get("constraints", {}).get(key)
        if value == ceiling:
            continue
        if (
            key.startswith("max_")
            and isinstance(value, (int, float))
            and isinstance(ceiling, (int, float))
            and value <= ceiling
        ):
            continue
        if key in privileged and value is False:
            continue
        raise AppPackageError("derived template removes or widens a constraint: " + key)

    def limits_subset(prior, candidate, label):
        for key, value in candidate.items():
            if (
                key not in prior
                and not key.startswith("max_")
                and not (key in privileged and value is False)
            ):
                raise AppPackageError(
                    "derived template adds an unbounded constraint: "
                    + label
                    + "/"
                    + key
                )
        for key, ceiling in prior.items():
            value = candidate.get(key)
            if value == ceiling:
                continue
            if (
                key.startswith("max_")
                and type(value) in (int, float)
                and type(ceiling) in (int, float)
                and 0 <= value <= ceiling
            ):
                continue
            if key in privileged and value is False:
                continue
            raise AppPackageError(
                "derived template widens operation constraints: " + label + "/" + key
            )

    for group in ("command_constraints", "query_constraints"):
        for operation in set(old.get(group, {})) | set(new.get(group, {})):
            limits_subset(
                old.get(group, {}).get(operation, {}),
                new.get(group, {}).get(operation, {}),
                group + "/" + operation,
            )
    for field in ("app_interfaces", "service_interfaces"):
        if new.get(field, {}) == old.get(field, {}):
            continue
        if any(str(key).startswith("$") for side in (old.get(field, {}), new.get(field, {})) for key in side):
            raise AppPackageError("derived template changes a symbolic peer interface: " + field)
        for app, operations in new.get(field, {}).items():
            prior = old.get(field, {}).get(app, {})
            if operations == prior:
                continue
            if not isinstance(operations, dict) or any(str(key).startswith("$") for key in (*prior, *operations)):
                raise AppPackageError("derived template changes a symbolic peer interface: " + field)
            for kind, names in operations.items():
                if names == prior.get(kind, []):
                    continue
                if type(names) is not list or type(prior.get(kind, [])) is not list or not set(names) <= set(prior.get(kind, [])):
                    raise AppPackageError(
                        "derived template adds a peer interface: " + field
                    )
    parent_roles = {role["role_id"]: role for role in parent.get("actor_roles", [])}
    for role in child.get("actor_roles", []):
        if parent_roles.get(role["role_id"]) != role:
            raise AppPackageError("derived template changes an Actor role ceiling")
    for alias, view in child.get("data_views", {}).items():
        prior = parent.get("data_views", {}).get(alias)
        if prior is None:
            raise AppPackageError("derived template adds a private data view: " + alias)
        for field in ("dataset_id", "table", "owner_ref"):
            if view.get(field) != prior.get(field):
                raise AppPackageError(
                    "derived template changes data ownership: " + alias
                )
        if view.get("writable") and not prior.get("writable"):
            raise AppPackageError(
                "derived template makes a read-only view writable: " + alias
            )
        if prior.get("fields") != "*" and (
            view.get("fields") == "*"
            or not set(view.get("fields", [])) <= set(prior.get("fields", []))
        ):
            raise AppPackageError("derived template widens data projection: " + alias)
        if any(
            view.get("where", {}).get(k) != v for k, v in prior.get("where", {}).items()
        ):
            raise AppPackageError("derived template widens data scope: " + alias)
