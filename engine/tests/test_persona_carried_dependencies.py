"""P0-13: a Persona upload is self-sufficient for its exact desktop-data pack.

The fixture is a real refined55 Persona (chen-mo) whose desktop pack
``cn-personal-desktop@2026.11.81035`` is absent from the repository registry,
the same situation that rejected the first refined55 submission.
"""

import json
from pathlib import Path
import shutil
import zipfile

import pytest

from lifeworld.plugins.packaging import PackageBuildError
from lifeworld.plugins.persona_submission import (
    DEPENDENCY_DIRECTORY,
    inspect_persona,
    install_persona_sources,
)
from lifeworld.apps.package_schema import AppPackageError

FIXTURE = Path(__file__).parent / "fixtures" / "carried_desktop_persona"
PERSONA = FIXTURE / "persona" / "chen-mo-rnext02-four-d6ac4ba055fede6b"
DESKTOP = "desktop-data/cn-personal-desktop/2026.11.81035"


def _zip(tmp_path, *, carry=True, tamper=False, extra=None):
    archive = tmp_path / "persona.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for path in sorted(PERSONA.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(PERSONA).as_posix())
        if carry:
            for path in sorted((FIXTURE / DESKTOP).rglob("*")):
                if not path.is_file():
                    continue
                data = path.read_bytes()
                if tamper and path.name == "manifest.json":
                    value = json.loads(data)
                    value["default_mtime"] += 1
                    data = json.dumps(value).encode()
                name = f"{DEPENDENCY_DIRECTORY}/{DESKTOP}/{path.relative_to(FIXTURE / DESKTOP).as_posix()}"
                bundle.writestr(name, data)
        if extra:
            bundle.writestr(extra, b"{}")
    return archive


@pytest.fixture
def empty_registry(tmp_path, monkeypatch):
    """A platform registry that does not hold the Persona's desktop pack."""
    root = tmp_path / "registry"
    (root / "desktop-data").mkdir(parents=True)
    monkeypatch.setenv("LIFEWORLD_CONTENT_PACKAGE_ROOT", str(root))
    return root


def test_platform_registry_alone_rejects_the_persona(tmp_path, empty_registry):
    with pytest.raises((AppPackageError, PackageBuildError), match="desktop data pack unavailable"):
        inspect_persona(_zip(tmp_path, carry=False))


def test_carried_desktop_pack_makes_the_upload_self_sufficient(tmp_path, empty_registry):
    carried = inspect_persona(_zip(tmp_path))
    manifest = json.loads((PERSONA / "package.json").read_text())
    assert carried["ref"] == "persona://chen-mo@" + manifest["release_id"]
    assert carried["manifest"]["filesystem"]["base_pack"] == "cn-personal-desktop@2026.11.81035"


def test_carrying_does_not_change_the_persona_identity(tmp_path, empty_registry):
    carried = inspect_persona(_zip(tmp_path))
    # Same Persona against a registry that does hold the pack, without carrying.
    shutil.copytree(FIXTURE / DESKTOP, empty_registry / DESKTOP)
    plain = inspect_persona(_zip(tmp_path, carry=False))
    assert carried["content_digest"] == plain["content_digest"]
    assert carried["source_tree_digest"] == plain["source_tree_digest"]


def test_tampered_carried_pack_fails_the_exact_digest(tmp_path, empty_registry):
    with pytest.raises((AppPackageError, PackageBuildError)):
        inspect_persona(_zip(tmp_path, tamper=True))


def test_only_desktop_data_may_be_carried(tmp_path, empty_registry):
    with pytest.raises(PackageBuildError, match="only carry desktop-data"):
        inspect_persona(_zip(tmp_path, extra=f"{DEPENDENCY_DIRECTORY}/app/x/1/app.json"))


def test_installed_persona_never_contains_carried_dependencies(tmp_path, empty_registry):
    registry = tmp_path / "compile-registry"
    install_persona_sources([_zip(tmp_path)], registry)
    installed = registry / "persona" / "chen-mo"
    files = [p.relative_to(installed).as_posix() for p in installed.rglob("*") if p.is_file()]
    assert files and not any(DEPENDENCY_DIRECTORY in f for f in files)
