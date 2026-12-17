"""Source-only Task checks. Never import a submitted plugin or run a world.

The public SDK carries a deterministic projection of this module and its pure
contracts. Platform assembly invokes the same check before resolving a world.
"""

from __future__ import annotations

from datetime import datetime
import ast
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .identity import validate_task_identity
from .run_spec import validate_run_spec
from .input_contract import (
    _validate_agent_runtime,
    _task_metadata_projection,
    _exact_fields,
    validate_initial_fact_selection,
)
from .runtime_capabilities import validate_app_interfaces
from .actor_scenario_schema import validate_actor_scenario
from .evaluation_schema import validate_evaluation
from ..verifier.record_contract import selection_order
from ..verifier.truth_catalog import current_verifier_truth_catalog

TASK_FIELDS = {
    "schema_id",
    "projection",
    "task_id",
    "release_id",
    "version",
    "metadata",
    "instruction",
    "world",
    "geography",
    "persona",
    "organizations",
    "components",
    "initial_facts",
    "organization_selection",
    "actors",
    "apps",
    "task_overlay",
    "opening",
    "data_overlay",
    "agent_runtime",
    "agent_filesystem",
    "desktop",
    "verifier",
    "development_smoke_fixture",
    "execution",
    "software",
    "requirements",
}
APP_FIELDS = {
    "ref",
    "grants",
    "initial_state",
    "binding",
    "interfaces",
    "deployment",
    "gui_client",
    # I-19: protected websites start signed in; false requires a login.
    "signed_in",
}
PLATFORM_CHECKS = [
    "Account, exam scope, task_id ownership and occupied release_id checks",
    "Exact published dependency digests, transitive dependencies and built clients",
    "Resolved organization instances, subjects, grants and world/data ownership",
    "Python imports and dependencies, initialization, opening history and live runtime",
]


def validate_task_fields(value):
    if not isinstance(value, dict):
        raise ValueError("Task manifest must be an object")
    _exact_fields(value, TASK_FIELDS, label="Task Package")
    validate_initial_fact_selection(value.get("initial_facts", []))
    return value


def validate_app_fields(value):
    if not isinstance(value, dict):
        raise ValueError("App installation must be an object")
    _exact_fields(value, APP_FIELDS, label="Task App Package installation")
    return value


def owned(root, name, *, directory=False):
    if (
        not isinstance(name, str)
        or not name
        or "\\" in name
        or Path(name).is_absolute()
    ):
        raise ValueError("Expected a relative path within the Task directory")
    target = root / name
    if not target.resolve().is_relative_to(root):
        raise ValueError("Referenced path escapes the Task directory: " + name)
    if any(p.is_symlink() for p in [target, *target.parents] if p != root.parent):
        raise ValueError("Referenced path contains a symlink: " + name)
    if not (target.is_dir() if directory else target.is_file()):
        raise ValueError("Referenced input does not exist: " + name)
    return target


def read_json(path):
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("JSON input exceeds 64 MiB")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("Duplicate JSON key: " + key)
            value[key] = item
        return value

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)


def unresolved(value):
    if isinstance(value, dict):
        return "$ref" in value or any(unresolved(v) for v in value.values())
    if isinstance(value, list):
        return any(unresolved(v) for v in value)
    return False


def check_task(root, *, software_roots=(), allow_development_smoke=False):
    root = Path(root).resolve()
    issues, checked, deferred = [], [], []

    def check(path, fn):
        try:
            result = fn()
            checked.append(path)
            return result
        except (ValueError, OSError, TypeError, KeyError, AttributeError) as error:
            issues.append(
                {
                    "path": path,
                    "message": str(error),
                    "category": getattr(
                        error, "evaluation_error_category", "invalid_input"
                    ),
                }
            )

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def obj(value, *, required=(), allowed=None):
        require(isinstance(value, dict), "Expected an object")
        require(
            not set(required) - set(value),
            "Missing fields: " + ", ".join(sorted(set(required) - set(value))),
        )
        if allowed is not None:
            require(
                not set(value) - set(allowed),
                "Unknown fields: " + ", ".join(sorted(set(value) - set(allowed))),
            )
        return value

    def component(value):
        return read_json(owned(root, value)) if isinstance(value, str) else obj(value)

    def ref(value, kind):
        require(
            isinstance(value, str)
            and re.fullmatch(
                r"[a-z]+://[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._-]*", value
            )
            is not None
            and value.startswith(kind + "://"),
            "Expected an exact " + kind + "://id@release reference",
        )

    task = check(
        "task.json", lambda: validate_task_fields(read_json(owned(root, "task.json")))
    )
    if task is not None:
        check(
            "task.json/schema_id",
            lambda: require(
                task.get("schema_id") == "lifeworld.task-package"
                and task.get("projection") == "authoring",
                "Expected an authoring lifeworld.task-package",
            ),
        )
        check(
            "task.json/task_id,version,release_id",
            lambda: validate_task_identity(task),
        )
        check("task.json/execution,software", lambda: validate_run_spec(task))
        if "requirements" in task:
            from .requirements import validate_bindings

            check(
                "task.json/requirements",
                lambda: validate_bindings(
                    task["requirements"],
                    text=owned(root, task["instruction"]).read_text(encoding="utf-8"),
                    evaluation=(
                        {"mode": "none"}
                        if task.get("verifier") == {"mode": "none"}
                        else read_json(owned(root, task["verifier"]["evaluation"]))
                    ),
                    actors=task["actors"],
                ),
            )
        check(
            "task.json/metadata",
            lambda: _task_metadata_projection(task.get("metadata")),
        )
        check(
            "task.json/agent_runtime",
            lambda: _validate_agent_runtime(task.get("agent_runtime")),
        )
        check(
            "task.json/instruction",
            lambda: require(
                bool(
                    owned(root, task.get("instruction"))
                    .read_text(encoding="utf-8")
                    .strip()
                ),
                "Instruction must not be empty",
            ),
        )

        def world():
            value = obj(
                task.get("world"),
                required={"ref", "epoch", "seed"},
                allowed={"ref", "epoch", "seed"},
            )
            ref(value["ref"], "world")
            require(type(value["seed"]) is int, "world.seed must be an integer")
            require(isinstance(value["epoch"], str), "world.epoch must be a timestamp")
            datetime.fromisoformat(value["epoch"].replace("Z", "+00:00"))

        check("task.json/world", world)

        def geography():
            value = obj(
                task.get("geography"),
                required={"ref", "content_digest"},
                allowed={"ref", "content_digest"},
            )
            ref(value["ref"], "geography")
            require(
                isinstance(value["content_digest"], str)
                and re.fullmatch("[0-9a-f]{64}", value["content_digest"]) is not None,
                "Geography content_digest must be its 64-character SHA256",
            )

        check("task.json/geography", geography)

        def persona(value):
            value = obj(
                value,
                required={"ref", "content_digest"},
                allowed={"ref", "content_digest"},
            )
            ref(value["ref"], "persona")
            require(
                isinstance(value["content_digest"], str)
                and re.fullmatch("[0-9a-f]{64}", value["content_digest"]) is not None,
                "Persona content_digest must be its 64-character SHA256",
            )

        def inline_mailhub_persona(value):
            value = obj(
                value,
                required={"inline", "persona_id", "identity"},
                allowed={"inline", "persona_id", "identity"},
            )
            require(
                value["inline"] is True,
                "Inline correspondent persona requires inline=true",
            )
            require(
                isinstance(value["persona_id"], str) and bool(value["persona_id"].strip()),
                "Inline correspondent persona_id must be nonempty text",
            )
            identity = obj(value["identity"])
            require(
                isinstance(identity.get("name"), str) and bool(identity["name"].strip()),
                "Inline correspondent identity.name must be nonempty text",
            )

        check("task.json/persona", lambda: persona(task.get("persona")))

        def desktop():
            value = obj(
                task.get("desktop"),
                required={"image", "locale", "timezone"},
                allowed={"image", "locale", "timezone", "native_software"},
            )
            for k in ("image", "locale", "timezone"):
                require(
                    isinstance(value[k], str) and bool(value[k].strip()),
                    "desktop." + k + " must be nonempty text",
                )
            ZoneInfo(value["timezone"])
            if "native_software" in value:
                rows = value["native_software"]
                require(
                    type(rows) is list and len(rows) <= 32,
                    "native_software must be at most 32 pinned selections",
                )
                seen = set()
                for row in rows:
                    row = obj(
                        row,
                        required={"ref", "manifest_sha256"},
                        allowed={"ref", "manifest_sha256"},
                    )
                    require(
                        type(row["ref"]) is str
                        and re.fullmatch(
                            r"native-software://[a-z0-9][a-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._-]*",
                            row["ref"],
                        )
                        is not None
                        and ".." not in row["ref"],
                        "native software requires a package and release reference",
                    )
                    require(
                        type(row["manifest_sha256"]) is str
                        and re.fullmatch(r"[a-f0-9]{64}", row["manifest_sha256"])
                        is not None,
                        "native software requires its manifest SHA256",
                    )
                    require(
                        row["ref"] not in seen, "duplicate native software selection"
                    )
                    seen.add(row["ref"])

        check("task.json/desktop", desktop)
        for field in ["task_overlay", "data_overlay"]:
            if field in task or field == "task_overlay":
                check(
                    "task.json/" + field, lambda field=field: component(task.get(field))
                )

        apps = task.get("apps")
        check(
            "task.json/apps",
            lambda: require(
                isinstance(apps, list)
                and (
                    bool(apps) or bool(task.get("desktop", {}).get("native_software"))
                ),
                "Task must install an App or native CLI software",
            ),
        )
        for index, app in enumerate(apps if isinstance(apps, list) else []):
            path = f"task.json/apps/{index}"
            value = check(
                path,
                lambda app=app: obj(
                    validate_app_fields(app), required={"ref", "interfaces"}
                ),
            )
            if value is None:
                continue
            check(path + "/ref", lambda app=app: ref(app["ref"], "app"))
            check(
                path + "/interfaces",
                lambda app=app: validate_app_interfaces(app["interfaces"]),
            )
            for field in ["grants", "binding", "initial_state"]:
                if field in app:
                    check(
                        path + "/" + field,
                        lambda app=app, field=field: (
                            {}
                            if app[field] is None
                            else component(app[field])
                            if field == "initial_state"
                            else obj(app[field])
                        ),
                    )

        actors = task.get("actors")
        if actors is not None:
            actors = check(
                "task.json/actors",
                lambda: obj(actors, allowed={"principal", "instances"}),
            )
            if actors is not None:
                rows = [("principal", actors.get("principal", {}))]
                instances = actors.get("instances", [])
                check(
                    "task.json/actors/instances",
                    lambda: require(
                        isinstance(instances, list), "instances must be an array"
                    ),
                )
                rows += [
                    (f"instances/{i}", row)
                    for i, row in enumerate(
                        instances if isinstance(instances, list) else []
                    )
                ]
                for label, row in rows:
                    path = "task.json/actors/" + label
                    row = check(path, lambda row=row: obj(row))
                    if row is None:
                        continue
                    check(
                        path,
                        lambda row=row: require(
                            "policy_ref" not in row,
                            "Actor policies belong to Persona; remove policy_ref",
                        ),
                    )
                    if label != "principal":
                        if row.get("role_ref") == "task:mailhub-contact":
                            check(
                                path + "/persona",
                                lambda row=row: inline_mailhub_persona(row.get("persona")),
                            )
                        else:
                            check(
                                path + "/persona",
                                lambda row=row: persona(row.get("persona")),
                            )
                    scenario = (
                        (row.get("config") or {}).get("scenario")
                        if isinstance(row.get("config", {}), dict)
                        else None
                    )
                    if scenario is not None:
                        if unresolved(scenario):
                            deferred.append(
                                path
                                + "/config/scenario: needs resolved composition references"
                            )
                        else:
                            check(
                                path + "/config/scenario",
                                lambda scenario=scenario: validate_actor_scenario(
                                    scenario
                                ),
                            )

        def evaluation():
            if task.get("verifier") == {"mode": "none"}:
                return
            verifier = obj(
                task.get("verifier"),
                required={"runner_ref", "evaluation"},
                allowed={"runner_ref", "evaluation"},
            )
            ref(verifier["runner_ref"], "verifier")
            value = component(verifier["evaluation"])
            if unresolved(value):
                deferred.append(
                    "verifier.evaluation: needs resolved composition references"
                )
                return
            result = validate_evaluation(
                value, catalog=current_verifier_truth_catalog()
            )
            selection_order(
                {v["id"]: v["record"] for v in result["truths"] if "record" in v}
            )

        if "verifier" in task:
            check("task.json/verifier", evaluation)
        elif not (allow_development_smoke and "development_smoke_fixture" in task):
            check(
                "task.json/verifier",
                lambda: require(False, "A formal Task requires verifier"),
            )
        if "verifier" in task and "development_smoke_fixture" in task:
            check(
                "task.json/verifier",
                lambda: require(
                    False, "Select verifier or development_smoke_fixture, not both"
                ),
            )

        if task.get("opening") is not None:

            def opening():
                value = obj(task["opening"])
                program = owned(root, value.get("program"))
                ast.parse(
                    program.read_text(encoding="utf-8"),
                    filename=str(program.relative_to(root)),
                )
                deferred.append(
                    "opening: syntax and file checked; execution, effects and settlement budget require assembly"
                )

            check("task.json/opening/program", opening)

        inputs_path = root / "task-inputs.json"
        if inputs_path.exists():

            def inputs():
                value = read_json(owned(root, "task-inputs.json"))
                for field in ["datasets", "data_overlays"]:
                    require(
                        isinstance(value.get(field), list), field + " must be an array"
                    )
                    for name in value[field]:
                        target = owned(root, name, directory=field == "datasets")
                        read_json(
                            target / "dataset.json" if field == "datasets" else target
                        )
                if value.get("content_dir") is not None:
                    owned(root, value["content_dir"], directory=True)

            check("task-inputs.json", inputs)

        # Optional downloaded software manifests enable product-level checks.
        # No package module, build hook or initializer is ever imported here.
        for source in software_roots:

            def software(source=source):
                base = Path(source).resolve()
                manifest = read_json(owned(base, "worldengine.json"))
                if not manifest.get("app"):
                    return
                product = read_json(owned(base, manifest["app"]))
                if manifest.get("app_contract"):
                    contract = read_json(owned(base, manifest["app_contract"]))
                    for field in ["operating_model", "supported_interfaces"]:
                        if field in contract:
                            product[field] = contract[field]
                for row in apps if isinstance(apps, list) else []:
                    if (
                        not isinstance(row, dict)
                        or row.get("ref")
                        != f"app://{product['app_id']}@{product['version']}"
                    ):
                        continue
                    selected = row["interfaces"]
                    require(
                        set(selected) <= set(product["supported_interfaces"]),
                        "Selected interfaces exceed the App implementation",
                    )
                    if unresolved(row.get("binding", {})):
                        deferred.append(
                            row["ref"]
                            + "/binding: needs resolved composition references"
                        )
                    else:
                        from .input_contract import validate_product_binding

                        validate_product_binding(
                            product["app_id"],
                            product["operating_model"],
                            row.get("binding", {}),
                        )

            check("software/" + str(source), software)
    return {
        "status": "preflight_failed" if issues else "preflight_passed",
        "issues": issues,
        "checked": checked,
        "deferred": deferred,
        "platform_checks": PLATFORM_CHECKS,
        "scope": "Source contracts only; no software or history execution and no guarantee of full assembly success",
    }
