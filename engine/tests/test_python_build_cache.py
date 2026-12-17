"""Cached wheels remain auditable and fail clearly when their inputs change."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import json
from pathlib import Path
import shutil
import subprocess
from threading import Barrier
from types import SimpleNamespace

import pytest

from lifeworld.plugins import python_build
from lifeworld.plugins.packaging import PackageBuildError


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("python-build-cache")
    author = root / "author"
    (author / "src/sample_cache").mkdir(parents=True)
    (author / "src/sample_cache/__init__.py").write_text('VALUE = "original"\n')
    (author / "pyproject.toml").write_text(
        '[build-system]\nrequires=["setuptools", "wheel"]\nbuild-backend="setuptools.build_meta"\n'
        '[project]\nname="we-cache-validation-fixture"\nversion="0.1.0"\n'
        '[tool.setuptools.packages.find]\nwhere=["src"]\n'
    )
    output = root / "built"
    output.mkdir()
    shutil.copytree(author, output / "source")
    lock = python_build.build_project(output / "source", output)
    return author, output, lock


def fresh_target(tmp_path, author):
    output = tmp_path / "next"
    output.mkdir()
    shutil.copytree(author, output / "source")
    return output


def test_reuses_actual_installed_wheel_and_records_its_runtime_lock(built, tmp_path):
    author, cache, lock = built
    output = fresh_target(tmp_path, author)
    result = python_build.build_project(output / "source", output, cache=cache)
    assert result == lock
    assert (
        output / "source/python/sample_cache/__init__.py"
    ).read_text() == 'VALUE = "original"\n'
    assert (output / "build-cache.log").is_file()
    assert not (output / "build.log").exists()
    assert "runtime_lock_digest" in result


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_lock",
        "bad_json",
        "missing_fields",
        "bad_wheels",
        "installed",
        "runtime_lock",
        "wheel",
        "extra_wheel",
        "build_tools",
    ],
)
def test_corrupt_cache_is_an_owned_error_not_a_silent_rebuild(
    built, tmp_path, corruption
):
    author, original_cache, _ = built
    cache = tmp_path / "cache"
    shutil.copytree(original_cache, cache)
    lock_path = cache / "python-build.json"
    if corruption == "missing_lock":
        lock_path.unlink()
    elif corruption == "bad_json":
        lock_path.write_text("{")
    elif corruption == "missing_fields":
        lock_path.write_text("{}")
    elif corruption == "bad_wheels":
        value = json.loads(lock_path.read_text())
        value["wheels"] = [None]
        lock_path.write_text(json.dumps(value))
    elif corruption == "installed":
        (cache / "source/python/sample_cache/__init__.py").write_text(
            "VALUE = 'changed'\n"
        )
    elif corruption == "runtime_lock":
        (cache / "source/python.lock.json").write_text("{}")
    elif corruption == "wheel":
        next((cache / "wheels").glob("*.whl")).write_bytes(b"truncated wheel")
    elif corruption == "extra_wheel":
        (cache / "wheels/untracked.whl").write_bytes(b"extra")
    else:
        shutil.rmtree(cache / "build-tools")
    output = fresh_target(tmp_path, author)
    with pytest.raises(PackageBuildError) as caught:
        python_build.build_project(output / "source", output, cache=cache)
    assert caught.value.stage == "build-cache"
    assert "rebuild this software revision" in str(caught.value)
    assert not (output / "source/python").exists()
    assert not (output / "build.log").exists()


def test_task_workspace_cache_preserves_the_build_toolchain(built, tmp_path):
    from lifeworld.plugins.task_build_workspace import _python_artifact

    author, _, _ = built
    first = fresh_target(tmp_path, author)
    cache = tmp_path / "task-cache"
    environment = python_build.build_environment()
    lock, hit = _python_artifact(first / "source", first, cache, environment)
    assert hit is False
    second = tmp_path / "reuse"
    second.mkdir()
    shutil.copytree(author, second / "source")
    restored, hit = _python_artifact(second / "source", second, cache, environment)
    assert hit is True and restored == lock
    assert (second / "build-tools").is_dir()
    assert (second / "build-wheels").is_dir()


def test_concurrent_publishers_keep_valid_local_outputs(built, tmp_path, monkeypatch):
    from lifeworld.plugins import task_build_workspace as workspace

    author, _, _ = built
    cache = tmp_path / "task-cache"
    environment = python_build.build_environment()
    ready = Barrier(2, timeout=120)

    def build(project, output):
        result = python_build.build_project(project, output)
        ready.wait()
        return result

    # Distributed workers can both observe a cache miss despite advisory locking.
    monkeypatch.setattr(
        workspace, "fcntl", SimpleNamespace(LOCK_EX=2, flock=lambda *args: None)
    )
    monkeypatch.setattr(workspace, "build_project", build)

    def publish(index):
        output = tmp_path / str(index)
        output.mkdir()
        shutil.copytree(author, output / "source")
        lock, hit = workspace._python_artifact(
            output / "source", output, cache, environment
        )
        return output, lock, hit

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, range(2)))

    assert all(hit is False for _, _, hit in results)
    assert not list(cache.glob(".publishing-*"))
    published = [path for path in cache.iterdir() if path.is_dir()]
    assert len(published) == 1
    # Validate both local outputs and the shared winner through the real consumer.
    for index, artifact in enumerate([row[0] for row in results] + published):
        check = tmp_path / f"validate-{index}"
        check.mkdir()
        shutil.copytree(author, check / "source")
        python_build.build_project(check / "source", check, cache=artifact)

    # A subsequent selection of a damaged cache still fails without rebuilding.
    (published[0] / "python-build.json").write_text("{}")
    monkeypatch.setattr(workspace, "build_project", python_build.build_project)
    check = fresh_target(tmp_path, author)
    with pytest.raises(PackageBuildError) as caught:
        workspace._python_artifact(check / "source", check, cache, environment)
    assert caught.value.stage == "build-cache"


@pytest.mark.parametrize(
    ("error_number", "destination", "accepted"),
    [
        (errno.EEXIST, "directory", True),
        (errno.ENOTEMPTY, "directory", True),
        (errno.EACCES, "directory", False),
        (errno.EEXIST, "file", False),
        (errno.EEXIST, "symlink", False),
        (errno.EEXIST, "missing", False),
    ],
)
def test_cache_publication_handles_only_directory_races(
    built, tmp_path, monkeypatch, error_number, destination, accepted
):
    from lifeworld.plugins import task_build_workspace as workspace

    author, original, original_lock = built
    output = fresh_target(tmp_path, author)
    cache = tmp_path / "task-cache"

    def build(project, part):
        return python_build.build_project(project, part, cache=original)

    def race(staging, target):
        if destination == "directory":
            shutil.copytree(staging, target)
        elif destination == "file":
            target.write_text("not a cache")
        elif destination == "symlink":
            target.symlink_to(original, target_is_directory=True)
        raise OSError(error_number, "publication conflict", str(target))

    monkeypatch.setattr(workspace, "build_project", build)
    monkeypatch.setattr(Path, "rename", race)
    if accepted:
        lock, hit = workspace._python_artifact(
            output / "source", output, cache, python_build.build_environment()
        )
        assert lock == original_lock and hit is False
    else:
        with pytest.raises(OSError) as caught:
            workspace._python_artifact(
                output / "source", output, cache, python_build.build_environment()
            )
        assert caught.value.errno == error_number
    assert not list(cache.glob(".publishing-*"))


@pytest.mark.parametrize("changed", ["source", "toolchain"])
def test_changed_source_or_toolchain_requires_a_new_build(
    built, tmp_path, monkeypatch, changed
):
    author, cache, _ = built
    output = fresh_target(tmp_path, author)
    if changed == "source":
        (output / "source/src/sample_cache/__init__.py").write_text("VALUE = 'new'\n")
    else:
        monkeypatch.setattr(python_build, "version", lambda name: "changed-version")
    with pytest.raises(PackageBuildError, match="does not match") as caught:
        python_build.build_project(output / "source", output, cache=cache)
    assert caught.value.stage == "build-cache"


def test_timeout_preserves_command_output_and_owned_stage(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            "pip", 1200, output=b"last successful download\n"
        )

    monkeypatch.setattr(python_build.subprocess, "run", timeout)
    with pytest.raises(PackageBuildError) as caught:
        python_build._run(["pip"], cwd=tmp_path, logfile=tmp_path / "dependencies.log")
    assert caught.value.stage == "dependencies"
    assert "last successful download" in (tmp_path / "dependencies.log").read_text()


@pytest.mark.parametrize("corruption", ["runtime", "installed", "fields", "native_abi"])
def test_runtime_rechecks_locked_environment_and_installed_content(
    built, tmp_path, corruption
):
    from lifeworld.plugins.packaging import python_runtime_root

    _, cache, _ = built
    source = tmp_path / "source"
    shutil.copytree(cache / "source", source)
    assert python_runtime_root(source) == source / "python"
    if corruption == "installed":
        (source / "python/sample_cache/__init__.py").write_text('VALUE = "changed"\n')
    else:
        path = source / "python.lock.json"
        lock = json.loads(path.read_text())
        if corruption == "runtime":
            lock["runtime_environment"]["sdk_digest"] = "sha256:" + "0" * 64
        elif corruption == "native_abi":
            libraries = lock["runtime_environment"]["native_libraries"]
            key = next(key for key in libraries if key.endswith("/libstdc++.so.6"))
            libraries[key] = "0" * 64
        else:
            lock.pop("runtime_environment")
        path.write_text(json.dumps(lock))
    with pytest.raises(PackageBuildError):
        python_runtime_root(source)
