"""Standalone Task submissions, with explicit local content and software inputs."""

from pathlib import Path
import hashlib
import json
import stat
import tempfile
import zipfile

from lifeworld.core.events import ENGINE_VERSION
from .packaging import (
    MAX_ARCHIVE_BYTES,
    MAX_EXPANDED_BYTES,
    PackageBuildError,
    directory_digest,
    write_json,
)
from .submission import submission_notes


def unpack_task(source, destination, *, manifest_name="task.json"):
    source = Path(source)
    destination = Path(destination)
    if source.is_dir():
        root = source.resolve()
    else:
        if (
            not source.is_file()
            or source.stat().st_size > MAX_ARCHIVE_BYTES
            or not zipfile.is_zipfile(source)
        ):
            raise PackageBuildError(
                "Task must be a directory or ZIP up to 256 MiB", stage="task-input"
            )
        destination.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            if (
                len(members) > 20000
                or sum(x.file_size for x in members) > MAX_EXPANDED_BYTES
            ):
                raise PackageBuildError(
                    "Expanded Task exceeds its archive budget", stage="task-input"
                )
            seen = set()
            for member in members:
                target = (destination / member.filename).resolve()
                if (
                    not target.is_relative_to(destination.resolve())
                    or ".." in Path(member.filename).parts
                    or "\\" in member.filename
                    or member.filename.startswith("/")
                    or stat.S_IFMT(member.external_attr >> 16) == stat.S_IFLNK
                    or target in seen
                ):
                    raise PackageBuildError(
                        "Task ZIP contains unsafe or duplicate paths",
                        stage="task-input",
                    )
                seen.add(target)
            archive.extractall(destination)
        roots = (
            [destination]
            if (destination / manifest_name).is_file()
            else [
                p
                for p in destination.iterdir()
                if p.is_dir() and (p / manifest_name).is_file()
            ]
        )
        if len(roots) != 1:
            raise PackageBuildError(
                f"Archive requires one {manifest_name} project root", stage="task-input"
            )
        root = roots[0]
    if not (root / manifest_name).is_file():
        raise PackageBuildError(f"Archive requires {manifest_name}", stage="task-input")
    return root


def task_inputs(root):
    root = Path(root).resolve()
    path = root / "task-inputs.json"
    empty = {"datasets": [], "data_overlays": [], "content_dir": None}
    if not path.exists():
        return empty
    raw = json.loads(path.read_text())
    if (
        type(raw) is not dict
        or set(raw) != {"schema_id", "engine_version", *empty}
        or raw["schema_id"] != "lifeworld.task-inputs"
        or raw["engine_version"] != ENGINE_VERSION
    ):
        raise PackageBuildError(
            "task-inputs.json requires the current Task inputs contract",
            stage="task-input",
        )

    def owned(value, directory):
        if (
            type(value) is not str
            or not value
            or Path(value).is_absolute()
            or ".." in Path(value).parts
        ):
            raise PackageBuildError(
                "Task input paths must stay inside the Task", stage="task-input"
            )
        p = (root / value).resolve()
        if not p.is_relative_to(root) or not (p.is_dir() if directory else p.is_file()):
            raise PackageBuildError(
                "Missing or escaping Task input: " + value, stage="task-input"
            )
        return p

    result = {}
    for key in ["datasets", "data_overlays"]:
        if type(raw[key]) is not list:
            raise PackageBuildError(key + " must be an array", stage="task-input")
        result[key] = [owned(x, key == "datasets") for x in raw[key]]
        if len(set(result[key])) != len(result[key]):
            raise PackageBuildError("Repeated Task input", stage="task-input")
    result["content_dir"] = (
        owned(raw["content_dir"], True) if raw["content_dir"] is not None else None
    )
    return result


def inspect_task(source):
    with tempfile.TemporaryDirectory(prefix="task-inspect-") as folder:
        root = unpack_task(Path(source), Path(folder) / "input")
        raw = json.loads((root / "task.json").read_text())
        from lifeworld.task_package.preflight import check_task

        preflight = check_task(root)
        if preflight["issues"]:
            raise PackageBuildError(
                "Task source preflight failed: "
                + json.dumps(preflight["issues"], ensure_ascii=False),
                stage="task-input",
            )
        if (
            raw.get("schema_id") != "lifeworld.task-package"
            or raw.get("projection") != "authoring"
        ):
            raise PackageBuildError(
                "Upload an authoring Task Package", stage="task-input"
            )
        from lifeworld.task_package.identity import validate_task_identity

        try:
            identity = validate_task_identity(raw)
        except ValueError as error:
            raise PackageBuildError(str(error), stage="task-input") from error
        from lifeworld.task_package.run_spec import validate_run_spec

        from lifeworld.task_package.compiler import _task_metadata_projection

        _task_metadata_projection(raw.get("metadata"))
        run_spec = validate_run_spec(raw)
        inputs = task_inputs(root)
        instruction = raw.get("instruction")
        if (
            type(instruction) is not str
            or Path(instruction).is_absolute()
            or not (root / instruction).resolve().is_relative_to(root)
        ):
            raise PackageBuildError(
                "Task requires an owned instruction file", stage="task-input"
            )
        text = (root / instruction).read_text(encoding="utf-8").strip()
        if not text:
            raise PackageBuildError(
                "Task instruction must not be empty", stage="task-input"
            )
        if "verifier" not in raw:
            raise PackageBuildError(
                "Task execution requires its business verifier; development smoke fixtures use the explicit development tool",
                stage="task-input",
            )
        from lifeworld.task_package.content_packages import content_package_root

        from lifeworld.task_package.content_packages import _PACKAGE_REF

        for field in ["world", "persona"]:
            reference = (
                raw.get(field, {}).get("ref")
                if isinstance(raw.get(field), dict)
                else None
            )
            match = (
                _PACKAGE_REF.fullmatch(reference)
                if isinstance(reference, str)
                else None
            )
            if match is None or match[1] != field:
                raise PackageBuildError(
                    f"Task {field}.ref must pin {field}://id@version",
                    stage="task-input",
                )
        match = _PACKAGE_REF.fullmatch(raw["world"]["ref"])
        world_id, world_version = match[2], match[3]
        world_relative = Path("world") / world_id / world_version / "package.json"
        registry = content_package_root()
        world_path = (
            (inputs["content_dir"] / world_relative)
            if inputs["content_dir"] is not None
            and (inputs["content_dir"] / world_relative).is_file()
            else registry / world_relative
        )
        organization_refs = {}
        world_organizations = []
        if world_path.is_file() and world_path.resolve().is_relative_to(
            (
                inputs["content_dir"]
                if inputs["content_dir"]
                and world_path.is_relative_to(inputs["content_dir"])
                else registry
            ).resolve()
        ):
            world_manifest = json.loads(world_path.read_text())
            world_organizations = world_manifest.get("organization_dependencies", [])
            excluded = raw.get("organization_selection", {}).get("exclude_refs", [])
            organization_refs = {
                ref.split("@")[0]: ref
                for ref in world_manifest.get("organization_dependencies", [])
                if ref not in excluded
            }
        organization_refs.update(
            {
                row["ref"].split("@")[0]: row["ref"]
                for row in raw.get("organizations", [])
            }
        )
        return {
            "world_organizations": world_organizations,
            "effective_components": [
                *[row["ref"] for row in raw.get("apps", [])],
                *organization_refs.values(),
                *(row["ref"] for row in raw.get("components", [])),
            ],
            "manifest": raw,
            **run_spec,
            **identity,
            "source_digest": directory_digest(root),
            "submission": submission_notes(root)
            if (root / "SUBMISSION.md").exists()
            else None,
            "instruction": text,
            "world_ref": raw["world"]["ref"],
            "geography": raw.get("geography"),
            "apps": raw.get("apps", []),
            "organizations": raw.get("organizations", []),
            "components": raw.get("components", []),
            "datasets": len(inputs["datasets"]),
            "has_opening": bool(raw.get("opening")),
        }


def compile_task_submission(
    source, output, *, software_sources=(), persona_sources=(), python_cache_root=None
):
    from .compiler import _copy, _run
    from .preview_data import prepare_preview_data

    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise PackageBuildError("Task build output must be empty")
    output.mkdir(parents=True, exist_ok=True)
    try:
        from .build_progress import build_stage

        with build_stage("task-input"):
            author = unpack_task(Path(source), output / "upload")
            root = output / "input"
            _copy(author, root)
            metadata = inspect_task(root)
            inputs = task_inputs(root)
            data = prepare_preview_data(
                root,
                output,
                dataset_sources=tuple(inputs["datasets"]),
                overlay_sources=tuple(inputs["data_overlays"]),
            )
        from .task_build_workspace import assemble_in_workspace

        task_dir, locks, stats = assemble_in_workspace(
            root,
            output,
            inputs=inputs,
            data=data,
            software_sources=software_sources,
            persona_sources=persona_sources,
            expected_software=metadata["software"],
            python_cache_root=python_cache_root,
        )
        env = {"LIFEWORLD_DATASET_BINDINGS": json.dumps(data.bindings)}
        import sys

        engine_dir = task_dir / "environment/lifeworld-engine"
        _run(
            [
                sys.executable,
                "-m",
                "lifeworld.plugins.cli",
                "verify-engine",
                str(engine_dir),
                "--diagnostics",
                str(output / "diagnostics"),
            ],
            cwd=Path(__file__).resolve().parents[2],
            logfile=output / "integration.log",
            progress=True,
            env={
                **env,
                "LIFEWORLD_CONTENT_PACKAGE_ROOT": str(output / "no-runtime-registry"),
            },
        )
        from lifeworld.task_package.harbor import harbor_case_inventory, _json_digest

        with build_stage("artifact-validation"):
            build = json.loads((task_dir / "lifeworld-build.json").read_text())
            if build["bundle_digest"] != _json_digest(
                harbor_case_inventory(task_dir, include_build_manifest=False)
            ):
                raise PackageBuildError(
                    "Task verification changed the sealed artifact", stage="integration"
                )
        verification = json.loads(
            (output / "integration.log").read_text().splitlines()[-1]
        )
        projection = json.loads((engine_dir / "task.json").read_text())
        instruction = (task_dir / "instruction.md").read_text().strip()
        lock = {
            "engine_version": ENGINE_VERSION,
            "task_source_digest": metadata["source_digest"],
            "software_sources": locks,
            "task_digest": directory_digest(task_dir),
        }
        write_json(output / "artifact.lock.json", lock)
        report = {
            "status": "compiled",
            "stage": "task",
            "task_id": metadata["task_id"],
            "release_id": metadata["release_id"],
            "version": metadata["version"],
            "execution": metadata["execution"],
            "source_digest": metadata["source_digest"],
            "task_dir": str(task_dir),
            "engine_dir": str(engine_dir),
            "software_sources": locks,
            "build_stats": stats,
            "artifact_digest": "sha256:"
            + hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest(),
            "instruction": instruction,
            "has_instruction": True,
            "instruction_summary": " ".join(instruction.split())[:300],
            "instruction_sha256": hashlib.sha256(instruction.encode()).hexdigest(),
            "preview_data": data.summary(),
            "verification_catalog": verification["verification_catalog"],
            "app_interfaces": projection["app_interfaces"],
            "environment_kwargs": {
                "engine_task_files": ["lifeworld-engine"],
                "engine_env": {"LIFEWORLD_TASK_PACKAGE": "/task/lifeworld-engine"},
                "engine_dataset_bindings": {
                    ref: {"controller_path": path}
                    for ref, path in data.bindings.items()
                },
            },
            "logs": [str(p) for p in sorted(output.rglob("*.log"))],
        }
        write_json(output / "report.json", report)
        return report
    except Exception as error:
        write_json(
            output / "report.json",
            {
                "status": "failed",
                "stage": getattr(error, "stage", "task"),
                "error": str(error),
            },
        )
        raise


def edit_task(source, output, changes):
    """Write a complete new archive; original sources are never changed."""
    from lifeworld.task_package.run_spec import validate_run_spec

    if not isinstance(changes, dict) or set(changes) != {"manifest", "instruction"}:
        raise PackageBuildError(
            "Task edits require manifest and instruction", stage="task-edit"
        )
    with tempfile.TemporaryDirectory(prefix="task-edit-") as temporary:
        root = unpack_task(Path(source), Path(temporary) / "input")
        if Path(source).is_dir():
            import shutil

            copied = Path(temporary) / "copy"
            shutil.copytree(root, copied)
            root = copied
        original = json.loads((root / "task.json").read_text())
        task = changes["manifest"]
        if not isinstance(task, dict) or any(
            task.get(key) != original.get(key)
            for key in [
                "schema_id",
                "projection",
                "task_id",
                "version",
                "instruction",
            ]
        ):
            raise PackageBuildError(
                "Task editing cannot change identity or instruction path",
                stage="task-edit",
            )
        validate_run_spec(task)
        text = changes["instruction"]
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode()) > 128 * 1024
        ):
            raise PackageBuildError(
                "Task instruction must be nonempty UTF-8 up to 128 KiB",
                stage="task-edit",
            )
        path = (root / task["instruction"]).resolve()
        if not path.is_relative_to(root.resolve()):
            raise PackageBuildError(
                "Instruction must stay inside Task", stage="task-edit"
            )
        write_json(root / "task.json", task)
        path.write_text(text, encoding="utf-8")
        inspect_task(root)
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(root))
        return inspect_task(output)


def check_task_artifact(output, expected_digest):
    from .packaging import directory_digest

    output = Path(output).resolve()
    lock = json.loads((output / "artifact.lock.json").read_text())
    actual = (
        "sha256:"
        + hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()
    )
    if (
        actual != expected_digest
        or directory_digest(output / "task") != lock["task_digest"]
    ):
        raise PackageBuildError(
            "Saved Task assembly is missing or changed; reassemble before running",
            stage="task-artifact",
        )
    from lifeworld.datasets.artifacts import load_artifact

    projection = json.loads(
        (output / "task/environment/lifeworld-engine/task.json").read_text()
    )
    report = json.loads((output / "report.json").read_text())
    locks = projection["data_plan"]["datasets"]
    bindings = report["environment_kwargs"].get("engine_dataset_bindings", {})
    if set(bindings) != {lock["ref"] for lock in locks}:
        raise PackageBuildError(
            "Saved Task must bind every locked dataset snapshot", stage="task-artifact"
        )
    for lock in locks:
        path = Path(bindings[lock["ref"]]["controller_path"]).resolve()
        if not path.is_relative_to(output):
            raise PackageBuildError(
                "Dataset snapshot leaves the saved Task artifact", stage="task-artifact"
            )
        artifact = load_artifact(path, expected_digest=lock["artifact_digest"])
        if artifact.lock() != lock:
            raise PackageBuildError(
                "Saved dataset differs from its world lock: " + lock["ref"],
                stage="task-artifact",
            )
    return {"status": "verified", "artifact_digest": actual}
