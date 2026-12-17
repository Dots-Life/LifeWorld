"""Relocated build helpers stage the same content identity without cache files."""

from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "harbor/scripts"


def test_staged_content_matches_image_identity_and_ignores_caches(tmp_path):
    identity = runpy.run_path(str(SCRIPTS / "engine_source_identity.py"))
    source = tmp_path / "source"
    for directory in identity["SOURCE_DIRECTORIES"]:
        path = source / directory
        path.mkdir(parents=True)
        (path / "content.txt").write_text(directory)
    for name in identity["BUILD_INPUTS"]:
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    cache = source / "lifeworld/__pycache__"
    cache.mkdir()
    (cache / "module.cpython-311.pyc").write_bytes(b"generated")
    preview = source / "lifeworld/gui/gui_previews"
    preview.mkdir(parents=True)
    (preview / "large-preview.txt").write_text("generated preview")
    output = tmp_path / "context"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "stage_engine_sources.py"),
            str(source),
            str(output),
        ],
        check=True,
    )
    assert not (output / "lifeworld/__pycache__").exists()
    assert not (output / "lifeworld/gui/gui_previews").exists()
    assert (output / "contracts/content.txt").read_text() == "contracts"
    assert identity["content_tag"](source) == identity["content_tag"](output)


def test_content_outside_engine_does_not_change_image_identity(tmp_path):
    import runpy

    module = runpy.run_path(
        str(
            Path(__file__).resolve().parents[1]
            / "harbor/scripts/engine_source_identity.py"
        )
    )
    for directory in module["SOURCE_DIRECTORIES"]:
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "runtime.py").write_text("value = 1\n")
    for relative in module["BUILD_INPUTS"]:
        p = tmp_path / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("build input\n")
    pack = tmp_path / "packages/world-data/city/1.0.0/manifest.json"
    pack.parent.mkdir(parents=True)
    pack.write_text('{"name":"第一座城市"}')
    before = module["content_tag"](tmp_path)
    pack.write_text('{"name":"第二座城市"}')
    assert module["content_tag"](tmp_path) == before
    (tmp_path / "lifeworld/runtime.py").write_text("value = 2\n")
    assert module["content_tag"](tmp_path) != before


def test_layered_image_identity_includes_an_immutable_base(tmp_path, monkeypatch):
    identity = runpy.run_path(str(SCRIPTS / "engine_source_identity.py"))
    for directory in identity["SOURCE_DIRECTORIES"]:
        (tmp_path / directory).mkdir()
    for relative in identity["BUILD_INPUTS"]:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixed source\n")
    monkeypatch.delenv("ENGINE_BASE_IMAGE", raising=False)
    default = identity["content_tag"](tmp_path)
    monkeypatch.setenv("ENGINE_BASE_IMAGE", "registry.example/engine@sha256:" + "1" * 64)
    first = identity["content_tag"](tmp_path)
    monkeypatch.setenv("ENGINE_BASE_IMAGE", "registry.example/engine@sha256:" + "2" * 64)
    assert identity["content_tag"](tmp_path) not in {default, first}
    monkeypatch.setenv("ENGINE_BASE_IMAGE", "")
    assert identity["content_tag"](tmp_path) == default
    for value in ["registry.example/engine:latest", "image@sha256:short", "image\nRUN arbitrary"]:
        monkeypatch.setenv("ENGINE_BASE_IMAGE", value)
        with pytest.raises(ValueError, match="immutable image digest"):
            identity["content_tag"](tmp_path)
