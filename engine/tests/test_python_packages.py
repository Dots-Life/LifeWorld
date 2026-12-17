"""Behavioral checks for independent, editable package artifacts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lifeworld.plugins.compiler import catalog
from lifeworld.plugins.packaging import PackageBuildError

ROOT = Path(__file__).resolve().parents[1]


def test_incompatible_compiled_dependency_fails_before_package_import(tmp_path):
    import sys

    from lifeworld.plugins.packaging import load_entrypoint

    source = tmp_path / "python" / "receipt"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("def create(): return 'loaded'\n")
    wrong_abi = "cp311" if sys.version_info[:2] != (3, 11) else "cp313"
    from lifeworld.package_runtime.environment import runtime_environment
    from lifeworld.plugins.packaging import directory_digest

    lock = {
        "engine_version": "lifeworld-v2.7",
        "python": "3.11.0" if wrong_abi == "cp311" else "3.13.7",
        "runtime_root": "python",
        "runtime_environment": runtime_environment(),
        "installed_digest": directory_digest(tmp_path / "python"),
        "wheels": [
            {
                "filename": f"pillow-11.3.0-{wrong_abi}-{wrong_abi}-manylinux_2_28_x86_64.whl",
                "sha256": "0" * 64,
            }
        ],
    }
    (tmp_path / "python.lock.json").write_text(json.dumps(lock))
    with pytest.raises(PackageBuildError, match="incompatible with Engine Python"):
        load_entrypoint(tmp_path, "receipt:create")
    lock["wheels"] = [{"filename": "receipt-1.0-py3-none-any.whl", "sha256": "0" * 64}]
    lock["python"] = sys.version.split()[0]
    (tmp_path / "python.lock.json").write_text(json.dumps(lock))
    assert load_entrypoint(tmp_path, "receipt:create")() == "loaded"


def test_catalog_contains_editable_code_and_system_contracts():
    items = catalog()["packages"]
    apps = [item for item in items if item["kind"] == "app"]
    assert len(apps) == 40
    assert all(
        item["operations"] and isinstance(item["system_capabilities"], list)
        for item in apps
    )
    assert len([item for item in items if item["kind"] == "organization"]) == 80


def test_absolute_imports_are_local_to_each_package_revision(tmp_path):
    from lifeworld.plugins.packaging import load_entrypoint

    for version, value in (("first", 1), ("second", 2)):
        source = tmp_path / version / "src/example"
        source.mkdir(parents=True)
        (source / "__init__.py").write_text("")
        (source / "values.py").write_text(f"VALUE = {value}\n")
        (source / "plugin.py").write_text(
            "from example.values import VALUE\n\ndef result():\n    return VALUE\n"
        )
    first = load_entrypoint(tmp_path / "first", "example.plugin:result")
    second = load_entrypoint(tmp_path / "second", "example.plugin:result")
    assert first() == 1
    assert second() == 2
    assert first() == 1
