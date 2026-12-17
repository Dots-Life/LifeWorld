"""Build and validate reusable installed Python artifacts, independently of a Task."""

from __future__ import annotations
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import shutil
import subprocess
import signal
import threading
import time
import sys
import sysconfig
import tomllib
import zipfile
from email.parser import BytesParser

from lifeworld.core.events import ENGINE_VERSION
from .packaging import PackageBuildError, directory_digest, write_json


def _run_live(command, *, cwd, env, build_timeout: float = 1800.0):
    """Forward owned phase events while verification runs; retain the full log."""
    from .opening_progress import OPENING_TIMEOUT_SEC

    output, errors = [], []
    started = time.monotonic()
    opening_started = None
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as process:

        def read():
            nonlocal opening_started
            try:
                for line in process.stdout:
                    output.append(line)
                    try:
                        value = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(value, dict) and value.get("event") in {
                        "build-stage",
                        "build-progress",
                    }:
                        if (
                            value.get("event") == "build-stage"
                            and value.get("stage") == "opening-history"
                        ):
                            if (
                                value.get("status") == "started"
                                and opening_started is None
                            ):
                                opening_started = time.monotonic()
                            elif value.get("status") in {"completed", "failed"}:
                                opening_started = None
                        print(line.rstrip(), file=sys.stderr, flush=True)
            except Exception as error:
                errors.append(error)

        reader = threading.Thread(target=read)
        reader.start()
        try:
            while process.poll() is None:
                now = time.monotonic()
                history_start = opening_started
                history_timeout = (
                    history_start is not None
                    and now - history_start >= OPENING_TIMEOUT_SEC
                )
                if history_timeout or now - started >= build_timeout + OPENING_TIMEOUT_SEC:
                    error = subprocess.TimeoutExpired(
                        command,
                        OPENING_TIMEOUT_SEC
                        if history_timeout
                        else build_timeout + OPENING_TIMEOUT_SEC,
                    )
                    error.stage = (
                        "opening-history" if history_timeout else "integration"
                    )
                    raise error
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
        except subprocess.TimeoutExpired as error:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            reader.join()
            error.stdout = "".join(output)
            raise
        finally:
            reader.join()
        if errors:
            raise errors[0]
        return subprocess.CompletedProcess(command, process.returncode, "".join(output))


def _build_command_timeout_sec() -> float:
    raw = os.environ.get("LIFEWORLD_DEVELOPMENT_BUILD_TIMEOUT_SEC", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return 1800.0


def _run(
    command: list[str], *, cwd: Path, logfile: Path, env=None, progress=False
) -> None:
    env = {**os.environ, **(env or {}), "PYTHONDONTWRITEBYTECODE": "1"}
    build_timeout = _build_command_timeout_sec()
    try:
        result = (
            _run_live(command, cwd=cwd, env=env, build_timeout=build_timeout)
            if progress
            else subprocess.run(
                command,
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=build_timeout,
            )
        )
    except subprocess.TimeoutExpired as error:
        output = error.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        logfile.write_text(
            output + f"\nBuild command timed out after {error.timeout} seconds.\n",
            encoding="utf-8",
        )
        raise PackageBuildError(
            f"{'Opening history' if getattr(error, 'stage', None) == 'opening-history' else 'Build command'} timed out after {error.timeout} seconds; see {logfile.name}",
            stage=getattr(error, "stage", logfile.stem),
        ) from error
    logfile.write_text(result.stdout, encoding="utf-8")
    if result.returncode:
        try:
            failure = json.loads(result.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            failure = None
        if (
            isinstance(failure, dict)
            and failure.get("status") == "failed"
            and isinstance(failure.get("stage"), str)
            and isinstance(failure.get("error"), str)
        ):
            raise PackageBuildError(
                failure["error"] + f" (see {logfile.name})", stage=failure["stage"]
            )
        raise PackageBuildError(
            f"Command failed ({result.returncode}); see {logfile.name}: {result.stdout[-4000:]}",
            stage=logfile.stem,
        )


def build_environment() -> dict:
    from lifeworld.package_runtime.environment import runtime_environment

    sdk = Path(__file__).resolve().parents[2] / "worldengine_sdk"
    build_tools = {}
    for package in ("pip", "setuptools", "wheel", "pytest"):
        try:
            build_tools[package] = version(package)
        except PackageNotFoundError as error:
            raise PackageBuildError(
                f"Build interpreter is missing {package}", stage="build"
            ) from error
    return {
        "engine_version": ENGINE_VERSION,
        "platform": sysconfig.get_platform(),
        "build_tools": build_tools,
        "python": sys.version,
        "sdk_digest": directory_digest(sdk),
        "builder_digest": hashlib.sha256(
            Path(__file__).read_bytes()
            + Path(__file__).with_name("wheel_fetch.py").read_bytes()
        ).hexdigest(),
        "runtime_environment": runtime_environment(),
    }


def _wheel_requirements(path):
    from lifeworld.package_runtime.build import requirements
    from .packaging import MAX_EXPANDED_BYTES

    with zipfile.ZipFile(path) as wheel:
        entries = wheel.infolist()
        if (
            len(entries) > 20000
            or sum(row.file_size for row in entries) > MAX_EXPANDED_BYTES
        ):
            raise PackageBuildError("Wheel exceeds archive limits", stage="build")
        for row in entries:
            name = Path(row.filename)
            if (
                name.is_absolute()
                or ".." in name.parts
                or "\\" in row.filename
                or (row.external_attr >> 16) & 0o170000 == 0o120000
            ):
                raise PackageBuildError("Wheel contains an unsafe path", stage="build")
        matches = [
            row
            for row in entries
            if row.filename.endswith(".dist-info/METADATA")
            and row.filename.count("/") == 1
        ]
        if len(matches) != 1:
            raise PackageBuildError(
                "Wheel must contain one distribution metadata file", stage="build"
            )
        data = BytesParser().parsebytes(wheel.read(matches[0]))
    return [str(req) for req in requirements(data.get_all("Requires-Dist", []))]


def _download(requirements, wheelhouse, output, *, stage):
    if not requirements:
        return
    _run(
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("wheel_fetch.py")),
            "download",
            "--only-binary=:all:",
            "--dest",
            str(wheelhouse),
            *requirements,
        ],
        cwd=output,
        logfile=output / f"{stage}.log",
    )
    for path in wheelhouse.glob("*.whl"):
        _wheel_requirements(path)


def _install(wheels, target, output, *, stage):
    _run(
        [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            "--no-compile",
            "--target",
            str(target),
            *map(str, wheels),
        ],
        cwd=output,
        logfile=output / f"{stage}.log",
    )


def _build_wheel(project, output):
    from lifeworld.package_runtime.build import (
        BuildSandbox,
        requirements,
        local_toolchain,
        copy_toolchain,
    )

    config = tomllib.loads((project / "pyproject.toml").read_text())
    system = config.get("build-system", {})
    if not isinstance(system, dict) or not isinstance(system.get("build-backend"), str):
        raise PackageBuildError(
            "Declare a PEP 517 build-system and build-backend", stage="build"
        )
    backend = system["build-backend"]
    paths = system.get("backend-path", [])
    if not isinstance(paths, list) or not all(
        isinstance(p, str)
        and not Path(p).is_absolute()
        and (project / p).resolve().is_relative_to(project.resolve())
        for p in paths
    ):
        raise PackageBuildError(
            "Build backend paths must stay inside the project", stage="build"
        )
    declared = [str(req) for req in requirements(system.get("requires", []))]
    toolchain = output / "build-tools"
    tool_wheels = output / "build-wheels"
    tool_wheels.mkdir()

    def prepare(values):
        selected = local_toolchain(values)
        if selected is not None:
            copy_toolchain(selected, toolchain)
        else:
            _download(values, tool_wheels, output, stage="build-dependencies")
            _install(
                sorted(tool_wheels.glob("*.whl")),
                toolchain,
                output,
                stage="build-tools",
            )

    prepare(declared)
    request = {"action": "build.wheel", "backend": backend, "backend_paths": paths}
    sandbox = BuildSandbox(project, toolchain)
    dynamic = sandbox.run(
        {**request, "hook": "requirements"}, output / "build-requirements.log"
    )
    dynamic = [str(req) for req in requirements(dynamic)]
    if dynamic:
        shutil.rmtree(toolchain)
        declared = list(dict.fromkeys(declared + dynamic))
        prepare(declared)
    sandbox = BuildSandbox(project, toolchain)
    name = sandbox.run({**request, "hook": "wheel"}, output / "build.log")
    sandbox.export_wheel(name, output / "wheels")
    return {
        "requirements": declared,
        "installed_digest": directory_digest(toolchain),
        "wheels_digest": directory_digest(tool_wheels),
    }


def build_project(project: Path, output: Path, *, cache: Path | None = None) -> dict:
    input_digest = directory_digest(project)
    fingerprint = build_environment()
    if cache is not None:
        try:
            lock = json.loads((cache / "python-build.json").read_text())
            required = {
                "input_digest",
                "environment",
                "installed_digest",
                "wheels",
                "runtime_lock_digest",
                "build_toolchain",
            }
            if not isinstance(lock, dict) or not required <= lock.keys():
                raise ValueError("python-build.json lacks required fields")
            if (
                not isinstance(lock["environment"], dict)
                or not isinstance(lock["wheels"], list)
                or not lock["wheels"]
            ):
                raise ValueError("python-build.json has invalid environment or wheels")
            if not all(
                isinstance(lock[key], str) and lock[key]
                for key in ("input_digest", "installed_digest", "runtime_lock_digest")
            ):
                raise ValueError("python-build.json has invalid digests")
            names = set()
            for wheel in lock["wheels"]:
                if not isinstance(wheel, dict) or set(wheel) != {"filename", "sha256"}:
                    raise ValueError("python-build.json has malformed wheel entries")
                name, checksum = wheel["filename"], wheel["sha256"]
                if (
                    not isinstance(name, str)
                    or Path(name).name != name
                    or not name.endswith(".whl")
                    or name in names
                ):
                    raise ValueError(
                        "python-build.json has invalid or repeated wheel filenames"
                    )
                if not isinstance(checksum, str) or len(checksum) != 64:
                    raise ValueError("python-build.json has invalid wheel digest")
                names.add(name)
        except (OSError, ValueError, TypeError) as error:
            raise PackageBuildError(
                f"Requested package build has no complete Python artifact: {error}; rebuild this software revision",
                stage="build-cache",
            ) from error
        if lock["input_digest"] != input_digest or lock["environment"] != fingerprint:
            raise PackageBuildError(
                "Requested package build does not match source or Python/SDK environment; rebuild this software revision",
                stage="build-cache",
            )
        build_tools = lock["build_toolchain"]
        if not isinstance(build_tools, dict) or set(build_tools) != {
            "requirements",
            "installed_digest",
            "wheels_digest",
        }:
            raise PackageBuildError(
                "Invalid cached build toolchain; rebuild this software revision",
                stage="build-cache",
            )
        for name, field in (
            ("build-tools", "installed_digest"),
            ("build-wheels", "wheels_digest"),
        ):
            if (
                not (cache / name).is_dir()
                or directory_digest(cache / name) != build_tools[field]
            ):
                raise PackageBuildError(
                    "Cached build toolchain digest mismatch; rebuild this software revision",
                    stage="build-cache",
                )
        installed = cache / "source/python"
        if (
            not installed.is_dir()
            or directory_digest(installed) != lock["installed_digest"]
        ):
            raise PackageBuildError(
                "Cached Python installation digest mismatch; rebuild this software revision",
                stage="build-cache",
            )
        runtime_lock = cache / "source/python.lock.json"
        if (
            not runtime_lock.is_file()
            or hashlib.sha256(runtime_lock.read_bytes()).hexdigest()
            != lock["runtime_lock_digest"]
        ):
            raise PackageBuildError(
                "Cached runtime lock digest mismatch; rebuild this software revision",
                stage="build-cache",
            )
        actual_wheels = {path.name for path in (cache / "wheels").glob("*.whl")}
        if actual_wheels != names:
            raise PackageBuildError(
                "Cached wheel set differs from its lock; rebuild this software revision",
                stage="build-cache",
            )
        for wheel in lock["wheels"]:
            path = cache / "wheels" / wheel["filename"]
            if hashlib.sha256(path.read_bytes()).hexdigest() != wheel["sha256"]:
                raise PackageBuildError(
                    "Cached wheel digest mismatch; rebuild this software revision",
                    stage="build-cache",
                )
        shutil.copytree(installed, project / "python")
        shutil.copytree(cache / "wheels", output / "wheels")
        shutil.copytree(cache / "build-tools", output / "build-tools")
        shutil.copytree(cache / "build-wheels", output / "build-wheels")
        shutil.copy2(runtime_lock, project / "python.lock.json")
        write_json(output / "python-build.json", lock)
        (output / "build-cache.log").write_text(
            "Reused verified Python artifact; current case tests still run.\n"
        )
        return lock
    wheelhouse = output / "wheels"
    wheelhouse.mkdir()
    build_tools = _build_wheel(project, output)
    wheels = list(wheelhouse.glob("*.whl"))
    if len(wheels) != 1:
        raise PackageBuildError(
            "Build must produce exactly one package wheel", stage="build"
        )
    dependencies = _wheel_requirements(wheels[0])
    _download(dependencies, wheelhouse, output, stage="dependencies")
    _install(
        sorted(wheelhouse.glob("*.whl")), project / "python", output, stage="install"
    )
    dependency_lock = [
        {"filename": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        for p in sorted(wheelhouse.glob("*.whl"))
    ]
    write_json(
        project / "python.lock.json",
        {
            "engine_version": ENGINE_VERSION,
            "python": sys.version.split()[0],
            "runtime_root": "python",
            "wheels": dependency_lock,
            "runtime_environment": fingerprint["runtime_environment"],
            "installed_digest": directory_digest(project / "python"),
        },
    )
    lock = {
        "input_digest": input_digest,
        "environment": fingerprint,
        "build_toolchain": build_tools,
        "wheels": dependency_lock,
        "installed_digest": directory_digest(project / "python"),
        "runtime_lock_digest": hashlib.sha256(
            (project / "python.lock.json").read_bytes()
        ).hexdigest(),
    }
    write_json(output / "python-build.json", lock)
    return lock
