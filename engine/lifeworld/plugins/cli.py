"""Machine-readable local and online Python package development commands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m lifeworld.plugins.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    user_role = commands.add_parser("create-user-role")
    user_role.add_argument("source", help="JSON authoring options, not executable source")
    compile_cmd = commands.add_parser("compile")
    compile_cmd.add_argument("source")
    compile_cmd.add_argument("--output", required=True)
    compile_cmd.add_argument("--package-build")
    task_compile = commands.add_parser("compile-task")
    task_compile.add_argument("source")
    task_compile.add_argument("--output", required=True)
    task_compile.add_argument("--software-source", action="append", default=[])
    task_compile.add_argument("--persona-source", action="append", default=[])
    task_compile.add_argument("--python-cache-root")
    task_compile.add_argument("--content-root")
    task_compile.add_argument("--dataset-root")
    workspace_compile = commands.add_parser("compile-workspace")
    workspace_compile.add_argument("source")
    workspace_compile.add_argument("--output", required=True)
    workspace_compile.add_argument("--content-root", required=True)
    workspace_compile.add_argument("--dataset-root", required=True)
    inspect_task = commands.add_parser("inspect-task")
    inspect_task.add_argument("source")
    inspect_persona = commands.add_parser("inspect-persona")
    inspect_persona.add_argument("source")
    inspect = commands.add_parser("inspect-source")
    inspect.add_argument("source")
    commands.add_parser("catalog")
    commands.add_parser("content-catalog")
    commands.add_parser("geography-catalog")
    init = commands.add_parser("init")
    init.add_argument("package_id")
    init.add_argument("--output", required=True)
    init.add_argument("--command", required=True)
    init.add_argument("--name", default="")
    init.add_argument("--version", default="0.1.0")
    export = commands.add_parser("export")
    export.add_argument("package_id")
    export.add_argument("--output", required=True)
    export.add_argument("--version", default="")
    export.add_argument("--kind", default="")
    verify = commands.add_parser("verify-engine")
    verify.add_argument("engine_dir")
    verify.add_argument("--diagnostics")
    build = commands.add_parser("build-task")
    build.add_argument("task")
    build.add_argument("--output", required=True)
    promote = commands.add_parser("promote")
    promote.add_argument("source")
    promote.add_argument("--repository", required=True)
    promote.add_argument("--provenance", required=True)
    check = commands.add_parser("check-task-artifact")
    check.add_argument("source")
    check.add_argument("--digest", required=True)
    edit = commands.add_parser("edit-task")
    edit.add_argument("source")
    edit.add_argument("--output", required=True)
    edit.add_argument("--changes", required=True)
    args = parser.parse_args(argv)
    try:
        from .compiler import catalog, compile_package, export_package, verify_engine

        if args.command == "create-user-role":
            from worldengine_sdk.roles import user_role

            result = user_role(**json.loads(Path(args.source).read_text()))
        elif args.command == "check-task-artifact":
            from .task_submission import check_task_artifact

            result = check_task_artifact(args.source, args.digest)
        elif args.command == "edit-task":
            from .task_submission import edit_task

            result = edit_task(
                args.source, args.output, json.loads(Path(args.changes).read_text())
            )
        elif args.command == "inspect-persona":
            from .persona_submission import inspect_persona
            result = inspect_persona(args.source)
        elif args.command == "inspect-task":
            from .task_submission import inspect_task

            result = inspect_task(args.source)
        elif args.command == "compile-workspace":
            import os

            from lifeworld.task_package.workspace import build_workspace_runtime
            os.environ["LIFEWORLD_CONTENT_PACKAGE_ROOT"] = str(Path(args.content_root).resolve(strict=True))
            os.environ["LIFEWORLD_DATASET_ROOT"] = str(Path(args.dataset_root).resolve(strict=True))
            compiled = build_workspace_runtime(args.source, args.output)
            result = {"status":"compiled", "kind":"workspace", "workspace_id":compiled.workspace_id,
                      "engine_version":"lifeworld-v2.7", "environment_digest":compiled.lock_projection()["environment_digest"]}
            (Path(args.output) / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        elif args.command == "compile-task":
            import os

            if args.content_root:
                os.environ["LIFEWORLD_CONTENT_PACKAGE_ROOT"] = str(
                    Path(args.content_root).resolve(strict=True)
                )
            if args.dataset_root:
                os.environ["LIFEWORLD_DATASET_ROOT"] = str(
                    Path(args.dataset_root).resolve(strict=True)
                )
            from .task_submission import compile_task_submission

            result = compile_task_submission(
                args.source,
                args.output,
                software_sources=tuple(args.software_source),
                persona_sources=tuple(args.persona_source),
                python_cache_root=args.python_cache_root,
            )
        elif args.command == "inspect-source":
            from .submission import inspect_source

            result = inspect_source(Path(args.source))
        elif args.command == "promote":
            from .promotion import promote_package

            result = promote_package(
                Path(args.source),
                Path(args.repository),
                **json.loads(Path(args.provenance).read_text()),
            )
        elif args.command == "compile":
            result = compile_package(
                args.source,
                args.output,
                package_build=args.package_build,
            )
        elif args.command == "init":
            from .scaffold import init_package

            result = init_package(
                args.package_id, Path(args.output), command=args.command, name=args.name, version=args.version
            )
        elif args.command == "content-catalog":
            from ..content.shared import content_catalog
            from ..task_package.content_packages import content_package_root

            result = content_catalog(content_package_root())
        elif args.command == "geography-catalog":
            from ..task_package.content_packages import geography_package_catalog

            result = geography_package_catalog()
        elif args.command == "catalog":
            result = catalog()
        elif args.command == "export":
            result = export_package(
                args.package_id, Path(args.output), version=args.version, kind=args.kind
            )
        elif args.command == "verify-engine":
            result = verify_engine(Path(args.engine_dir), diagnostics_dir=args.diagnostics)
        else:
            from lifeworld.task_package.harbor import build_harbor_case

            build_harbor_case(args.task, args.output)
            result = {"task_dir": str(Path(args.output).resolve())}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary returns structured failures
        print(
            json.dumps(
                {
                    "status": "failed",
                    "stage": getattr(exc, "stage", "runtime"),
                    "error": str(exc),
                },
                ensure_ascii=False,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
