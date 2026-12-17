"""Build trusted Python projects into portable, runnable Harbor task artifacts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from lifeworld.core.events import ENGINE_VERSION
from .manifest import load_manifest
from .submission import source_metadata
from .packaging import PackageBuildError, directory_digest, unpack_source, write_json


from .python_build import _run, build_project


def _parallel_copy_tree(source: Path, target: Path, *, max_workers: int = 16) -> None:
    """Copy a local directory tree to a destination in parallel.

    Preserves regular file metadata and symlinks while avoiding serial per-file
    RPC latency on shared or mounted filesystems.
    """
    directories: list[Path] = []
    entries: list[tuple[Path, Path]] = []
    for current, dirs, files in os.walk(source):
        current_path = Path(current)
        relative = current_path.relative_to(source)
        dest_dir = target / relative if relative != Path(".") else target
        directories.append(dest_dir)
        for dirname in list(dirs):
            candidate = current_path / dirname
            if candidate.is_symlink():
                entries.append((candidate, dest_dir / dirname))
                dirs.remove(dirname)
        for filename in files:
            entries.append((current_path / filename, dest_dir / filename))
    for dest_dir in directories:
        dest_dir.mkdir(parents=True, exist_ok=True)

    def copy_one(item: tuple[Path, Path]) -> None:
        src, dst = item
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)

    if not entries:
        return
    workers = max(1, min(max_workers, len(entries)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for _ in executor.map(copy_one, entries):
            pass


def _copy(
    source: Path,
    target: Path,
    *,
    registry: bool = False,
) -> None:
    from .packaging import validate_source_tree

    validate_source_tree(source)
    ignored = shutil.ignore_patterns(
        "__pycache__", "*.pyc", ".git", "build", "dist", "*.egg-info"
    )

    def ignore(directory, names):
        result = set(ignored(directory, names))
        if registry and Path(directory) == source:
            result.add("dataset")
        return result

    shutil.copytree(source, target, ignore=ignore)


def catalog() -> dict:
    from lifeworld.task_package.content_packages import content_package_root

    rows = []
    for path in sorted(content_package_root().glob("*/*/*/worldengine.json")):
        manifest = load_manifest(path.parent)
        row = {
            "package_id": manifest.package_id,
            "release_id": manifest.release_id,
            "display_name": manifest.value["display_name"],
            "package_version": manifest.version,
            "kind": manifest.kind,
            "source_dir": str(path.parent.resolve()),
        }
        if manifest.app:
            if manifest.value.get("app_contract"):
                app = json.loads(
                    (path.parent / manifest.value["app_contract"]).read_text()
                )
                row.update(
                    app_id=app.get("app_id", manifest.package_id),
                    operations=[
                        {"name": item["name"], "kind": item["kind"]}
                        for item in app["operations"]
                    ],
                    system_capabilities=app.get("system_capabilities", []),
                )
            else:
                app = json.loads((path.parent / manifest.app).read_text())
                row.update(
                    app_id=app["app_id"],
                    operations=[
                        {"name": item["name"], "kind": item["interaction_kind"]}
                        for item in app["interaction"]["operations"]
                    ],
                    system_capabilities=[
                        item["capability"]
                        for item in app["requested_permissions"]["kernel"]
                    ],
                )
        rows.append(row)
    return {"engine_version": ENGINE_VERSION, "packages": rows}


def export_package(
    package_id: str, output: Path, *, version: str = "", kind: str = ""
) -> dict:
    matches = [
        item
        for item in catalog()["packages"]
        if item["package_id"] == package_id
        and (not version or item["package_version"] == version)
        and (not kind or item["kind"] == kind)
    ]
    if len(matches) != 1:
        raise PackageBuildError(
            f"Export requires one installed package; matches={len(matches)}"
        )
    row = matches[0]
    with tempfile.TemporaryDirectory(prefix="worldengine-export-") as temporary:
        root = Path(temporary) / "source"
        _copy(Path(row["source_dir"]), root)
        source_metadata(root)
        output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(root.rglob("*")):
                if (
                    path.is_file()
                    and "__pycache__" not in path.parts
                    and path.suffix != ".pyc"
                ):
                    archive.write(path, path.relative_to(root))
        return {
            **row,
            "archive": str(output.resolve()),
            "source_digest": directory_digest(root),
        }


def _publish_package_logs(work: Path, output: Path) -> None:
    for log_file in sorted(work.glob("*.log")):
        if log_file.is_file():
            shutil.copy2(log_file, output / log_file.name)


def _publish_package_outputs(work: Path, project: Path, output: Path) -> None:
    """Publish only sealed build artifacts, cache inputs, and logs to output."""
    for name in ("wheels", "build-tools", "build-wheels", "client-artifacts"):
        src = work / name
        if src.is_dir():
            shutil.copytree(src, output / name)
    for name in ("python-build.json",):
        src = work / name
        if src.is_file():
            shutil.copy2(src, output / name)
    python_dir = project / "python"
    if python_dir.is_dir():
        (output / "source").mkdir(parents=True, exist_ok=True)
        shutil.copytree(python_dir, output / "source" / "python")
    runtime_lock = project / "python.lock.json"
    if runtime_lock.is_file():
        (output / "source").mkdir(parents=True, exist_ok=True)
        shutil.copy2(runtime_lock, output / "source" / "python.lock.json")
    _publish_package_logs(work, output)


def compile_package(source, output, *, package_build=None):
    """Validate software and its private datasets without assembling a world."""
    from .private_data import sources
    from .preview_data import prepare_preview_data

    output = Path(output).resolve()
    if output.exists() and any(output.iterdir()):
        raise PackageBuildError("Build output must be a new or empty directory")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lifeworld-package-build-") as temporary:
        work = Path(temporary)
        try:
            uploaded = unpack_source(Path(source).resolve(), work / "upload")
            frozen = work / "input"
            _copy(uploaded, frozen)
            metadata = source_metadata(frozen)
            project = work / "source"
            _copy(frozen, project)
            manifest = load_manifest(project)
            if manifest.value.get("app_contract"):
                from .scaffold import compile_app_contract

                compile_app_contract(project, manifest.value)
                manifest = load_manifest(project)
            data = prepare_preview_data(
                project,
                work,
                dataset_sources=tuple(sources(project, manifest.value)),
                overlay_sources=(),
            )
            built = build_project(
                project,
                work,
                cache=Path(package_build).resolve() if package_build else None,
            )
            if (project / "tests").is_dir():
                from lifeworld.package_runtime.build import run_author_tests

                run_author_tests(project, work, datasets=data.bindings)
            if manifest.app:
                from lifeworld.apps.package_schema import load_app_package

                load_app_package(project)
            if manifest.organization:
                from lifeworld.task_package.content_packages import (
                    load_content_package_directory,
                )

                with tempfile.TemporaryDirectory(
                    prefix="organization-validation-"
                ) as directory:
                    root = Path(directory) / "project"
                    _copy(project, root)
                    if manifest.organization != "package.json":
                        shutil.copy2(
                            root / manifest.organization, root / "package.json"
                        )
                    body = json.loads((root / "package.json").read_text())
                    load_content_package_directory(
                        root,
                        reference=f"organization://{body['package_id']}@{manifest.version}",
                    )
            client_artifacts = []
            if manifest.app:
                from lifeworld.apps.client_delivery import (
                    build_artifact,
                    artifact_digest,
                )
                from lifeworld.apps.package_schema import load_app_package

                app_package = load_app_package(project)
                for variant in app_package.client.delivery_variants:
                    raw = build_artifact(project, variant)
                    destination = (
                        work
                        / "client-artifacts"
                        / app_package.app_id
                        / (variant["id"] + ".zip")
                    )
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(raw)
                    client_artifacts.append(
                        {
                            "app_id": app_package.app_id,
                            "variant": variant["id"],
                            "artifact_digest": artifact_digest(raw),
                        }
                    )
            _publish_package_outputs(work, project, output)
            lock = {
                "client_artifacts": client_artifacts,
                "engine_version": ENGINE_VERSION,
                "source_digest": metadata["source_digest"],
                "python_build": built,
                "private_data": data.summary(),
            }
            write_json(output / "artifact.lock.json", lock)
            report = {
                "status": "compiled",
                "stage": "package",
                "task_dir": None,
                "engine_dir": None,
                "package_id": manifest.package_id,
                "release_id": manifest.release_id,
                "display_name": manifest.value["display_name"],
                "package_version": manifest.version,
                "kind": manifest.kind,
                "source_digest": metadata["source_digest"],
                "submission": metadata["submission"],
                "components": metadata["components"],
                "private_data": data.summary(),
                "artifact_digest": "sha256:"
                + hashlib.sha256(
                    json.dumps(lock, sort_keys=True).encode()
                ).hexdigest(),
                "lockfile": str(output / "artifact.lock.json"),
                "logs": [str(p) for p in sorted(output.rglob("*.log"))],
            }
            write_json(output / "report.json", report)
            return report
        except Exception as exc:
            _publish_package_logs(work, output)
            write_json(
                output / "report.json",
                {
                    "status": "failed",
                    "stage": getattr(exc, "stage", "package"),
                    "error": str(exc),
                },
            )
            raise


def _install_case_content(content_dir: Path, registry: Path) -> None:
    from lifeworld.task_package.content_packages import load_content_package_directory

    for kind in sorted(content_dir.iterdir()):
        if kind.name.startswith("."):
            continue
        if (
            kind.name
            not in {
                "world",
                "persona",
                "organization",
                "component",
                "app",
                "world-data",
                "desktop-data",
                "native-software",
            }
            or not kind.is_dir()
        ):
            raise PackageBuildError(
                f"Unsupported test content directory: {kind.name}", stage="test-case"
            )
        for identity in sorted(kind.iterdir()):
            if not identity.is_dir():
                raise PackageBuildError(
                    f"Content identity must be a directory: {identity.name}",
                    stage="test-case",
                )
            for version in sorted(identity.iterdir()):
                if not version.is_dir():
                    raise PackageBuildError(
                        "Content versions must be directories", stage="test-case"
                    )
                ref = f"{kind.name}://{identity.name}@{version.name}"
                if kind.name == "native-software":
                    from lifeworld.native_software.manifest import load_package

                    native = load_package(version)
                    if (native["package_id"], native["release_id"]) != (
                        identity.name,
                        version.name,
                    ):
                        raise PackageBuildError(
                            f"Native software identity mismatch: {ref}",
                            stage="test-case",
                        )
                elif kind.name == "world-data":
                    from lifeworld.world_data.packs import load_world_data_pack

                    load_world_data_pack(version, reference=ref)
                elif kind.name == "desktop-data":
                    from lifeworld.task_package.agent_filesystem import (
                        load_desktop_data_pack,
                    )

                    load_desktop_data_pack(version, identity.name + "@" + version.name)
                elif kind.name == "app":
                    from lifeworld.apps.package_schema import load_app_package

                    loaded = load_app_package(version)
                    if loaded.app_id != identity.name or loaded.version != version.name:
                        raise PackageBuildError(
                            f"Test content identity mismatch: {ref}", stage="test-case"
                        )
                elif kind.name == "component":
                    loaded = load_manifest(version)
                    if (
                        loaded.kind != "component"
                        or loaded.package_id != identity.name
                        or loaded.version != version.name
                    ):
                        raise PackageBuildError(
                            f"Test component identity mismatch: {ref}",
                            stage="test-case",
                        )
                else:
                    load_content_package_directory(version, reference=ref)
                destination = registry / kind.name / identity.name / version.name
                if destination.exists():
                    if directory_digest(destination) != directory_digest(version):
                        raise PackageBuildError(
                            f"Test content conflicts with existing {ref}; use a distinct content version",
                            stage="test-case",
                        )
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                _copy(version, destination)
                registration = (
                    registry
                    / ".sources"
                    / kind.name
                    / identity.name
                    / (version.name + ".json")
                )
                registration.unlink(missing_ok=True)


def _dependency_selections(task: dict, registry: Path) -> dict[str, dict[str, str]]:
    """Mirror effective World defaults and explicit Task component selection."""
    from lifeworld.task_package.content_packages import load_content_package_directory

    reference = task["world"]["ref"]
    scheme, separator, identity = reference.partition("://")
    package_id, at, version = identity.partition("@")
    directory = (registry / "world" / package_id / version).resolve()
    if (
        scheme != "world"
        or not separator
        or not at
        or not directory.is_relative_to(registry.resolve())
    ):
        raise PackageBuildError(
            f"Invalid dependency World: {reference}", stage="test-case"
        )
    world = load_content_package_directory(directory, reference=reference)
    excluded = set(task.get("organization_selection", {}).get("exclude_refs", []))
    organizations = {
        ref.split("@", 1)[0]: ref
        for ref in world.manifest.get("organization_dependencies", [])
        if ref not in excluded
    }
    organizations.update(
        {
            row["ref"].split("@", 1)[0]: row["ref"]
            for row in task.get("organizations", [])
        }
    )
    return {
        "organization": organizations,
        "component": {
            row["ref"].split("@", 1)[0]: row["ref"]
            for row in task.get("components", [])
        },
        "app": {
            row["ref"].split("@", 1)[0]: row["ref"] for row in task.get("apps", [])
        },
    }


def _compile_authoring(
    template,
    output,
    *,
    content_dir=None,
    dependencies=(),
    persona_sources=(),
    preview_data=None,
    data_environment=None,
    workspace=None,
):
    from lifeworld.task_package.content_packages import content_package_root

    workspace = Path(workspace) if workspace is not None else output
    registry = workspace / "registry"
    _copy(
        content_package_root(),
        registry,
        registry=True,
    )
    if content_dir is not None:
        _install_case_content(content_dir, registry)
    if persona_sources:
        from .persona_submission import install_persona_sources

        install_persona_sources(persona_sources, registry)
    task_source = workspace / "task-source"
    _copy(template, task_source)
    task_json = json.loads((task_source / "task.json").read_text())
    selected_manifests = tuple(dependencies)
    selections = _dependency_selections(task_json, registry) if dependencies else {}
    identities = set()
    for component_manifest in selected_manifests:
        for kind, field in (
            ("app", component_manifest.app),
            ("organization", component_manifest.organization),
            (
                "component",
                "worldengine.json" if component_manifest.kind == "component" else "",
            ),
        ):
            if field:
                body = json.loads((component_manifest.root / field).read_text())
                identity = (kind, body["app_id" if kind == "app" else "package_id"])
                if identity in identities:
                    raise PackageBuildError(
                        f"Multiple submitted sources select component {identity}",
                        stage="test-case",
                    )
                identities.add(identity)
        for kind, field, entries in (
            ("app", component_manifest.app, "apps"),
            ("organization", component_manifest.organization, "organizations"),
            (
                "component",
                "worldengine.json" if component_manifest.kind == "component" else "",
                "components",
            ),
        ):
            if not field:
                continue
            component = json.loads((component_manifest.root / field).read_text())
            component_id = component["app_id" if kind == "app" else "package_id"]
            declared = selections[kind].get(f"{kind}://{component_id}")
            expected = f"{kind}://{component_id}@{component_manifest.version}"
            if declared is None:
                raise PackageBuildError(
                    f"Dependency {expected} is not selected in the effective World/Task composition",
                    stage="test-case",
                )
            if declared != expected:
                raise PackageBuildError(
                    f"Dependency version conflict: World/Task selects {declared}, submitted source is {expected}",
                    stage="test-case",
                )
            destination = registry / kind / component_id / component_manifest.version
            # A preview explicitly selects this submitted component. Remove its
            # old source pointer from the private registry before installing it.
            registrations = registry / ".sources" / kind / component_id
            if kind == "app" and registrations.is_dir():
                shutil.rmtree(registrations)
            elif registrations.is_dir():
                (registrations / (component_manifest.version + ".json")).unlink(
                    missing_ok=True
                )
            if kind == "app" and destination.parent.is_dir():
                # This private build registry represents one selected world. The
                # submitted package explicitly replaces that App's pinned version.
                for installed_version in destination.parent.iterdir():
                    if (
                        installed_version.is_dir()
                        and installed_version.name != component_manifest.version
                    ):
                        shutil.rmtree(installed_version)
            if destination.exists():
                shutil.rmtree(destination)
            _copy(component_manifest.root, destination)
            if kind != "component" and field != (
                "app.json" if kind == "app" else "package.json"
            ):
                shutil.copy2(
                    component_manifest.root / field,
                    destination / ("app.json" if kind == "app" else "package.json"),
                )
    from .private_data import selected_sources
    from .preview_data import PreviewData, prepare_preview_data

    if preview_data is None:
        preview_data = PreviewData()
    bundled = prepare_preview_data(
        task_source,
        output / "software-data",
        dataset_sources=tuple(selected_sources(task_json, registry)),
        overlay_sources=(),
    )
    bundled.apply(task_source, registry, task_json)
    if preview_data is not None:
        for key, value in bundled.artifacts.items():
            if key in preview_data.artifacts and (
                preview_data.artifacts[key].ref != value.ref
                or preview_data.artifacts[key].source_digest != value.source_digest
            ):
                raise PackageBuildError(
                    f"Task dataset replaces software-owned {key}; use a Task data overlay",
                    stage="private-data",
                )
            preview_data.artifacts.setdefault(key, value)
        preview_data.dependencies.update(bundled.dependencies)
        preview_data.apply(task_source, registry, task_json)
        data_environment = {
            **(data_environment or {}),
            "LIFEWORLD_DATASET_BINDINGS": json.dumps(preview_data.bindings),
        }
    # Dataset bytes are published separately and mounted through the data plan.
    # Remove only build-owned source copies before runtime package hashes form.
    from .private_data import sources as private_sources

    for descriptor in registry.rglob("worldengine.json"):
        project_manifest = json.loads(descriptor.read_text())
        paths = private_sources(descriptor.parent, project_manifest)
        if "private_data" in project_manifest:
            for path in paths:
                shutil.rmtree(path)
            project_manifest.pop("private_data")
            write_json(descriptor, project_manifest)
    write_json(task_source / "task.json", task_json)
    env = {
        **os.environ,
        **(data_environment or {}),
        "LIFEWORLD_CONTENT_PACKAGE_ROOT": str(registry),
        "LIFEWORLD_DATASET_SOURCE_ROOT": os.environ.get(
            "LIFEWORLD_DATASET_SOURCE_ROOT",
            str(content_package_root() / "dataset" / "source"),
        ),
    }
    task_dir = output / "task"
    stage_locally = workspace.resolve() != Path(output).resolve()
    build_output = workspace / "task" if stage_locally else task_dir
    if stage_locally and build_output.exists():
        shutil.rmtree(build_output)
    _run(
        [
            sys.executable,
            "-m",
            "lifeworld.plugins.cli",
            "build-task",
            str(task_source),
            "--output",
            str(build_output),
        ],
        cwd=Path(__file__).resolve().parents[2],
        logfile=output / "task-build.log",
        env=env,
    )
    if stage_locally:
        if task_dir.exists():
            shutil.rmtree(task_dir)
        _parallel_copy_tree(build_output, task_dir)
        shutil.rmtree(build_output)
    projection = json.loads(
        (task_dir / "environment/lifeworld-engine/task.json").read_text()
    )
    preview_data.freeze_selected(
        projection["data_plan"]["datasets"], output / "datasets"
    )
    return task_dir


def verify_engine(engine_dir: Path, *, diagnostics_dir=None) -> dict:
    from lifeworld.task_package.compiler import load_engine_bundle
    from lifeworld.task_package.world_builder import build_task_world
    from lifeworld.server.service import WorldMCPService
    from lifeworld.gui.renderer import get_renderer
    from lifeworld.apps.document_store import ScopedDocumentStore

    from .build_progress import build_stage, emit

    storage = (
        tempfile.TemporaryDirectory(prefix="worldengine-package-files-")
        if diagnostics_dir is None
        else None
    )
    document_root = (
        Path(storage.name)
        if storage is not None
        else Path(diagnostics_dir) / "documents"
    )
    with build_stage("world-initialization"):
        task = load_engine_bundle(engine_dir)
        if not task.opening:
            emit("opening-history", "skipped")
        world = build_task_world(
            task,
            document_store=ScopedDocumentStore(document_root),
            stage_context=build_stage,
            diagnostics_dir=diagnostics_dir,
        )
    service = WorldMCPService(world)
    actions = 0
    pages = 0
    selected = task.app_interfaces()
    cli_queries = {}
    cli_requires_package_tests = []
    with build_stage("interface-validation"):
        for app_id, app in world.apps.items():
            context = app_id
            try:
                actions += len(app.list_tools()) if "cli" in selected[app_id] else 0
                if "cli" in selected[app_id]:
                    operations = app._package_manifest.interaction.operations
                    query = next(
                        (
                            item
                            for item in operations
                            if item.interaction_kind == "query"
                            and not item.input_schema.get("required")
                        ),
                        None,
                    )
                    if query is None:
                        cli_requires_package_tests.append(app_id)
                    else:
                        context = f"{app_id}.{query.name}"
                        service.call_tool(context, {})
                        cli_queries[app_id] = query.name
                if "gui" not in selected[app_id]:
                    continue
                context = f"{app_id}/index"
                renderer = get_renderer(app_id, app._package_manifest)
                if renderer is not None:
                    html = renderer(world, service).render("index")
                    if "<html" not in html.lower():
                        raise ValueError("App did not render an HTML page")
                    pages += 1
            except Exception as error:
                raise PackageBuildError(
                    f"{context}: {error}", stage="interface-validation"
                ) from error
    if storage is not None:
        storage.cleanup()
    return {
        "status": "ready",
        "apps": sorted(world.apps),
        "actions": actions,
        "pages": pages,
        "cli_queries": cli_queries,
        "cli_requires_package_tests": cli_requires_package_tests,
        "verification_catalog": __import__(
            "lifeworld.verifier.record_projection", fromlist=["verification_catalog"]
        ).verification_catalog(world),
    }
