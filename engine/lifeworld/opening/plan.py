"""Compile a Task-owned history into a closed, reproducible business program."""

from __future__ import annotations
from copy import deepcopy
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import shutil

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.clock import parse_world_datetime
from lifeworld.core.events import ENGINE_VERSION
from lifeworld.composition.values import References, digest, name, resolve

SCHEMA = "lifeworld.opening-program"

_RUNNER = r"""
import contextlib, importlib.util, json, sys
from pathlib import Path
root, script, sdk = map(Path, sys.argv[1:])
sys.path[:0] = [str(sdk), str(root)]
from worldengine_sdk.history import History
request = json.load(sys.stdin)
history = History(**request)
# A generator receives values and a recorder only. It never receives a World,
# runtime context, credentials or a callback that can mutate live state.
def audit(event, arguments):
    if event.startswith(("socket.", "subprocess.")) or event in {"os.system", "os.exec", "os.posix_spawn"}:
        raise RuntimeError("history generation does not allow network/process side effects")
    if event == "open":
        mode = arguments[1]
        flags = arguments[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & (1 | 2 | 64 | 512 | 1024)):
            raise RuntimeError("history generation is read-only")
sys.addaudithook(audit)
spec = importlib.util.spec_from_file_location("task_history", script)
module = importlib.util.module_from_spec(spec)
with contextlib.redirect_stdout(sys.stderr):
    spec.loader.exec_module(module)
    value = module.build(history)
if value is not None:
    raise ValueError("build(history) records calls and must return None")
print(json.dumps(history.program(), ensure_ascii=False, allow_nan=False))
"""


def _generate(root: Path, script: Path, *, seed, starts_at, parameters, references):
    # Only the SDK and Task are added to the isolated child's module path.
    with tempfile.TemporaryDirectory(prefix="lifeworld-history-") as temporary:
        sdk_root = Path(temporary)
        import worldengine_sdk

        shutil.copytree(
            Path(worldengine_sdk.__file__).parent,
            sdk_root / "worldengine_sdk",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                _RUNNER,
                str(root),
                str(script),
                str(sdk_root),
            ],
            input=json.dumps(
                dict(
                    seed=seed,
                    starts_at=starts_at,
                    parameters=parameters,
                    references=references,
                )
            ),
            capture_output=True,
            text=True,
            cwd=root,
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=30,
        )
        if result.returncode:
            raise AppPackageError(
                "Task history generator failed: " + result.stderr[-6000:]
            )
        if len(result.stdout) > 8 * 1024 * 1024:
            raise AppPackageError(
                "Task history program exceeds the compilation output budget"
            )
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise AppPackageError(
                "Task history generator did not produce JSON"
            ) from exc


def _results(value):
    if isinstance(value, dict):
        if "$result" in value:
            row = value["$result"]
            if (
                set(value) != {"$result"}
                or not isinstance(row, dict)
                or set(row) != {"step", "pointer"}
                or not isinstance(row["step"], str)
                or not isinstance(row["pointer"], str)
                or (row["pointer"] and not row["pointer"].startswith("/"))
            ):
                raise AppPackageError(
                    "history result references require step and JSON pointer"
                )
            return {row["step"]}
        return set().union(*(_results(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(_results(v) for v in value)) if value else set()
    return set()


def _resolve_initial(value, refs):
    if isinstance(value, dict):
        if "$result" in value:
            _results(value)
            return deepcopy(value)
        if "$ref" in value:
            return resolve(value, refs)
        return {k: _resolve_initial(v, refs) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_initial(v, refs) for v in value]
    return deepcopy(value)


def validate_program(value):
    fields = {
        "schema_id",
        "engine_version",
        "starts_at",
        "handoff_at",
        "max_steps",
        "max_moments",
        "steps",
        "source_digest",
        "content_digest",
    }
    if (
        type(value) is not dict
        or set(value) != fields
        or value["schema_id"] != SCHEMA
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise AppPackageError("opening program must use the current closed contract")
    begin = parse_world_datetime(value["starts_at"])
    finish = parse_world_datetime(value["handoff_at"])
    if begin > finish:
        raise AppPackageError("history begins after the Task handoff")
    if any(
        type(value[k]) is not int or value[k] < 1 for k in ("max_steps", "max_moments")
    ):
        raise AppPackageError("history requires positive execution budgets")
    if not isinstance(value["steps"], list) or len(value["steps"]) > value["max_steps"]:
        raise AppPackageError("history step budget exceeded")
    seen, previous = set(), begin
    for step in value["steps"]:
        if not isinstance(step, dict):
            raise AppPackageError("history steps must be objects")
        key = name(step.get("id"), "opening step")
        if key in seen:
            raise AppPackageError("duplicate history step: " + key)
        kind = step.get("kind")
        expected = (
            {"id", "kind", "at", "actual", "expected"}
            if kind == "check"
            else {"id", "kind", "at", "target", "operation", "inputs", "expected"}
        )
        if kind in {"organization", "app"}:
            expected.add("actor")
        if kind == "actor":
            expected.add("outcome")
        if kind not in {"app", "organization", "actor", "check"} or set(step) != expected:
            raise AppPackageError(key + ": unsupported history instruction or fields")
        at = parse_world_datetime(step["at"])
        if not previous <= at <= finish:
            raise AppPackageError(
                key + ": history must be chronological and end by handoff"
            )
        previous = at
        if _results(step) - seen:
            raise AppPackageError(key + ": missing, forward or cyclic result reference")
        if kind != "check":
            if (
                not all(
                    isinstance(step[k], str) and step[k]
                    for k in ("target", "operation")
                )
                or type(step["inputs"]) is not dict
                or not isinstance(step["expected"], list)
            ):
                raise AppPackageError(key + ": invalid business invocation")
            for assertion in step["expected"]:
                if (
                    type(assertion) is not dict
                    or set(assertion) != {"pointer", "equals"}
                    or not isinstance(assertion["pointer"], str)
                ):
                    raise AppPackageError(
                        key + ": expected values require pointer and equals"
                    )
        if kind in {"organization", "app"} and not isinstance(step["actor"], str):
            raise AppPackageError(
                key + ": actor must be an explicit identity reference"
            )
        if kind == "actor" and (not isinstance(step["outcome"], str) or not step["outcome"]):
            raise AppPackageError(key + ": actor action requires an explicit outcome")
        seen.add(key)
    if (
        digest({k: v for k, v in value.items() if k != "content_digest"})
        != value["content_digest"]
    ):
        raise AppPackageError("opening program digest mismatch")
    return deepcopy(value)


def compile_opening(root, declaration, *, seed, handoff_at, references=None):
    if declaration is None:
        return None
    if type(declaration) is not dict or set(declaration) != {
        "program",
        "starts_at",
        "parameters",
        "max_steps",
        "max_moments",
    }:
        raise AppPackageError(
            "opening requires program, starts_at, parameters and execution budgets"
        )
    root = Path(root).resolve()
    relative = declaration["program"]
    if not isinstance(relative, str) or Path(relative).is_absolute():
        raise AppPackageError("history program must be Task-relative")
    path = (root / relative).resolve()
    if (
        not path.is_relative_to(root)
        or not path.is_file()
        or path.suffix not in {".py", ".json"}
    ):
        raise AppPackageError("history program must be an owned Python or JSON file")
    refs = References.from_lock(references or {})
    parameters = _resolve_initial(declaration["parameters"], refs)
    if not isinstance(parameters, dict):
        raise AppPackageError("history parameters must be an object")
    if path.suffix == ".py":
        steps = _generate(
            root,
            path,
            seed=seed,
            starts_at=declaration["starts_at"],
            parameters=parameters,
            references=refs.lock(),
        )
    else:
        steps = json.loads(path.read_text())
    from lifeworld.task_package.content_packages import _directory_digest

    plan = dict(
        schema_id=SCHEMA,
        engine_version=ENGINE_VERSION,
        starts_at=declaration["starts_at"],
        handoff_at=handoff_at,
        max_steps=declaration["max_steps"],
        max_moments=declaration["max_moments"],
        steps=_resolve_initial(steps, refs),
        source_digest=_directory_digest(root),
    )
    plan["content_digest"] = digest(plan)
    return validate_program(plan)
