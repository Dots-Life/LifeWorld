"""Build Task intermediates locally; publish only sealed outputs and Python caches."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import errno
import fcntl
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

from .compiler import _copy, _compile_authoring
from .build_progress import build_stage
from .manifest import load_manifest
from .packaging import PackageBuildError, directory_digest, unpack_source, write_json
from .python_build import build_environment, build_project
from .scaffold import compile_app_contract


def _progress(message):
    print(message, file=sys.stderr, flush=True)


def _python_artifact(project, part, cache_root, environment):
    if cache_root is None:
        return build_project(project, part), False
    key = hashlib.sha256(
        json.dumps(
            {"source": directory_digest(project), "environment": environment},
            sort_keys=True,
        ).encode()
    ).hexdigest()
    cache_root.mkdir(parents=True, exist_ok=True)
    target = cache_root / key
    with (cache_root / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists():
            # A selected but malformed cache is an owned error, never a silent rebuild.
            return build_project(project, part, cache=target), True
        built = build_project(project, part)
        staging = Path(tempfile.mkdtemp(prefix=".publishing-", dir=cache_root))
        try:
            _copy(project, staging / "source")
            shutil.copytree(part / "wheels", staging / "wheels")
            shutil.copytree(part / "build-tools", staging / "build-tools")
            shutil.copytree(part / "build-wheels", staging / "build-wheels")
            shutil.copy2(part / "python-build.json", staging / "python-build.json")
            try:
                staging.rename(target)
            except OSError as error:
                if (
                    error.errno not in {errno.EEXIST, errno.ENOTEMPTY}
                    or target.is_symlink()
                    or not target.is_dir()
                ):
                    raise
                # Another worker published first despite the advisory lock. Keep
                # our independently built output; do not consume or overwrite
                # its cache. Future readers still validate every cached artifact.
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return built, False


def assemble_in_workspace(
    root,
    output,
    *,
    inputs,
    data,
    software_sources,
    persona_sources,
    expected_software,
    python_cache_root,
):
    start = time.monotonic()
    cache_root = (
        Path(python_cache_root).resolve() if python_cache_root is not None else None
    )
    with tempfile.TemporaryDirectory(prefix="lifeworld-task-build-") as temporary:
        workspace = Path(temporary)
        count = len(software_sources)
        results = [None] * count
        _progress(f"准备 {count} 份软件；构建中间文件使用本地临时目录。")

        def prepare(index, source):
            part = workspace / "software" / str(index)
            part.mkdir(parents=True)
            author = unpack_source(Path(source), part / "upload")
            source_digest = directory_digest(author)
            project = part / "source"
            _copy(author, project)
            manifest = load_manifest(project)
            if manifest.value.get("app_contract"):
                compile_app_contract(project, manifest.value)
                manifest = load_manifest(project)
            built, hit = _python_artifact(project, part, cache_root, environment)
            logs = output / "software" / str(index)
            logs.mkdir(parents=True)
            for path in part.glob("*.log"):
                shutil.copy2(path, logs / path.name)
            write_json(logs / "python-build.json", built)
            return (
                manifest,
                {
                    "package_id": manifest.package_id,
                    "release_id": manifest.release_id,
                    "kind": manifest.kind,
                    "package_version": manifest.version,
                    "source_digest": source_digest,
                    "wheels": built["wheels"],
                },
                hit,
            )

        with build_stage("software-build"):
            environment = build_environment()
            with ThreadPoolExecutor(max_workers=min(4, max(1, count))) as executor:
                futures = {
                    executor.submit(prepare, index, source): index
                    for index, source in enumerate(software_sources)
                }
                for completed, future in enumerate(as_completed(futures), 1):
                    index = futures[future]
                    results[index] = future.result()
                    manifest, _, hit = results[index]
                    _progress(
                        f"软件 {completed}/{count}：{manifest.package_id}（"
                        + ("复用已验证 Python 产物" if hit else "已构建并校验")
                        + "）"
                    )
            locks = [row[1] for row in results]
            expected = {
                (
                    x["kind"],
                    x["package_id"],
                    x["release_id"],
                    x["version"],
                    x["source_digest"],
                )
                for x in expected_software
            }
            actual = {
                (
                    x["kind"],
                    x["package_id"],
                    x["release_id"],
                    x["package_version"],
                    x["source_digest"],
                )
                for x in locks
            }
            if expected != actual:
                raise PackageBuildError(
                    "Software sources differ from Task's saved exact revisions",
                    stage="task-software",
                )
        software_seconds = time.monotonic() - start
        _progress("开始装配世界与私有数据；开场历史将在运行时初始化后执行。")
        with build_stage("world-assembly"):
            task_dir = _compile_authoring(
                root,
                output,
                content_dir=inputs["content_dir"],
                dependencies=tuple(row[0] for row in results),
                persona_sources=persona_sources,
                preview_data=data,
                data_environment={
                    "LIFEWORLD_DATASET_BINDINGS": json.dumps(data.bindings)
                },
                workspace=workspace,
            )
    # Temporary source registries are gone before the caller verifies the sealed world.
    _progress("装配产物已生成；接下来初始化运行时、执行开场历史并检查应用接口。")
    return (
        task_dir,
        locks,
        {
            "software_total": count,
            "software_cache_hits": sum(row[2] for row in results),
            "software_seconds": round(software_seconds, 3),
            "assembly_seconds": round(time.monotonic() - start - software_seconds, 3),
        },
    )
