from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.mirror_evaluation_schema import (
    CATALOG_SOURCE,
    WORLD_RECORD_CONTRACT_RELATIVE,
    HARBOR_RECORD_CONTRACT_RELATIVE,
    WORLD_DOCUMENT_EVIDENCE_RELATIVE,
    HARBOR_DOCUMENT_EVIDENCE_RELATIVE,
    WORLD_FILE_DISCOVERY_RELATIVE,
    HARBOR_FILE_DISCOVERY_RELATIVE,
    WORLD_FOLLOWUP_RELATIVE,
    HARBOR_FOLLOWUP_RELATIVE,
    WORLD_ARTIFACT_SCHEMA_RELATIVE,
    HARBOR_ARTIFACT_SCHEMA_RELATIVE,
    CORPUS_FILES,
    CORPUS_RELATIVE,
    HARBOR_CATALOG_RELATIVE,
    CAPABILITY_CATALOG_SOURCE,
    HARBOR_CAPABILITY_CATALOG_RELATIVE,
    WORLD_CAPABILITY_CATALOG_RELATIVE,
    HARBOR_SCHEMA_RELATIVE,
    TRUTHS_RELATIVE,
    WORLD_CATALOG_RELATIVE,
    render_harbor_schema,
)


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_evaluation_contract_drift.py"
WORLD_SCHEMA_RELATIVE = Path("lifeworld/task_package/evaluation_schema.py")


def _two_checkouts(tmp_path: Path) -> tuple[Path, Path]:
    world = tmp_path / "producer-checkout"
    harbor = tmp_path / "consumer-checkout"
    source = ROOT / WORLD_SCHEMA_RELATIVE
    world_schema = world / WORLD_SCHEMA_RELATIVE
    world_schema.parent.mkdir(parents=True)
    world_schema.write_bytes(source.read_bytes())

    for relative in (CORPUS_RELATIVE, TRUTHS_RELATIVE):
        (world / relative).mkdir(parents=True)
        (harbor / relative).mkdir(parents=True)
        for name in CORPUS_FILES:
            artifact = (ROOT / relative / name).read_bytes()
            (world / relative / name).write_bytes(artifact)
            (harbor / relative / name).write_bytes(artifact)

    harbor_schema = harbor / HARBOR_SCHEMA_RELATIVE
    harbor_schema.parent.mkdir(parents=True)
    harbor_schema.write_text(
        render_harbor_schema(source.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    # The catalog is copied, not projected: it is engine-free by construction,
    # so both checkouts run the identical module.
    # The runtime capability catalog is mirrored too, so a synthetic checkout
    # that omitted it would report drift for a file nobody had edited.
    capabilities = CAPABILITY_CATALOG_SOURCE.read_bytes()
    world_capabilities = world / WORLD_CAPABILITY_CATALOG_RELATIVE
    world_capabilities.parent.mkdir(parents=True, exist_ok=True)
    world_capabilities.write_bytes(capabilities)
    harbor_capabilities = harbor / HARBOR_CAPABILITY_CATALOG_RELATIVE
    harbor_capabilities.parent.mkdir(parents=True, exist_ok=True)
    harbor_capabilities.write_bytes(capabilities)

    artifact_schema = (ROOT / WORLD_ARTIFACT_SCHEMA_RELATIVE).read_bytes()
    (world / WORLD_ARTIFACT_SCHEMA_RELATIVE).write_bytes(artifact_schema)
    (harbor / HARBOR_ARTIFACT_SCHEMA_RELATIVE).write_bytes(artifact_schema)

    catalog = CATALOG_SOURCE.read_bytes()
    world_catalog = world / WORLD_CATALOG_RELATIVE
    world_catalog.parent.mkdir(parents=True, exist_ok=True)
    world_catalog.write_bytes(catalog)
    harbor_catalog = harbor / HARBOR_CATALOG_RELATIVE
    harbor_catalog.parent.mkdir(parents=True, exist_ok=True)
    harbor_catalog.write_bytes(catalog)
    record_contract = (ROOT / WORLD_RECORD_CONTRACT_RELATIVE).read_bytes()
    (world / WORLD_RECORD_CONTRACT_RELATIVE).write_bytes(record_contract)
    (harbor / HARBOR_RECORD_CONTRACT_RELATIVE).write_bytes(record_contract)
    followup = (ROOT / WORLD_FOLLOWUP_RELATIVE).read_bytes()
    (world / WORLD_FOLLOWUP_RELATIVE).write_bytes(followup)
    (harbor / HARBOR_FOLLOWUP_RELATIVE).write_bytes(followup)
    for world_relative, harbor_relative in (
        (WORLD_DOCUMENT_EVIDENCE_RELATIVE, HARBOR_DOCUMENT_EVIDENCE_RELATIVE),
        (WORLD_FILE_DISCOVERY_RELATIVE, HARBOR_FILE_DISCOVERY_RELATIVE),
    ):
        content = (ROOT / world_relative).read_bytes()
        for checkout, relative in ((world, world_relative), (harbor, harbor_relative)):
            target = checkout / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    return world, harbor


def _check(*, world: Path, harbor: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--world-root",
            str(world.relative_to(cwd)),
            "--harbor-root",
            str(harbor.relative_to(cwd)),
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def test_real_checkout_check_accepts_arbitrary_relative_checkout_paths(tmp_path):
    world, harbor = _two_checkouts(tmp_path)

    result = _check(world=world, harbor=harbor, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "Harbor evaluation contract mirror is current.\n"


@pytest.mark.parametrize(
    ("owner", "relative_path"),
    [
        ("world", WORLD_SCHEMA_RELATIVE),
        ("world", WORLD_RECORD_CONTRACT_RELATIVE),
        ("harbor", HARBOR_RECORD_CONTRACT_RELATIVE),
        ("world", WORLD_FOLLOWUP_RELATIVE),
        ("harbor", HARBOR_FOLLOWUP_RELATIVE),
        ("harbor", HARBOR_SCHEMA_RELATIVE),
        ("harbor", CORPUS_RELATIVE / "README.md"),
        ("harbor", CORPUS_RELATIVE / "corpus.json"),
        ("harbor", HARBOR_CATALOG_RELATIVE),
        ("harbor", TRUTHS_RELATIVE / "corpus.json"),
    ],
)
def test_real_checkout_check_rejects_manual_drift_without_repairing_it(
    tmp_path: Path,
    owner: str,
    relative_path: Path,
):
    world, harbor = _two_checkouts(tmp_path)
    target = (world if owner == "world" else harbor) / relative_path
    before = target.read_bytes() + b"# manual drift\n"
    target.write_bytes(before)

    result = _check(world=world, harbor=harbor, cwd=tmp_path)

    assert result.returncode == 1
    assert "mirror is stale" in result.stderr
    assert target.read_bytes() == before


def test_real_checkout_check_owns_malformed_projection_error(tmp_path):
    world, harbor = _two_checkouts(tmp_path)
    source = world / WORLD_SCHEMA_RELATIVE
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "from ..apps.package_schema import AppPackageError",
            "",
        ),
        encoding="utf-8",
    )

    result = _check(world=world, harbor=harbor, cwd=tmp_path)

    assert result.returncode == 2
    assert "World contract projection is malformed" in result.stderr
    assert "Traceback" not in result.stderr


def test_real_checkout_check_rejects_cross_checkout_symlink(tmp_path):
    world, harbor = _two_checkouts(tmp_path)
    source = world / CORPUS_RELATIVE / "README.md"
    destination = harbor / CORPUS_RELATIVE / "README.md"
    destination.unlink()
    destination.symlink_to(source)

    result = _check(world=world, harbor=harbor, cwd=tmp_path)

    assert result.returncode == 2
    assert "destination must not be a symlink" in result.stderr


def test_real_checkout_check_rejects_non_current_corpus_cardinality(tmp_path):
    world, harbor = _two_checkouts(tmp_path)
    corpus_path = world / CORPUS_RELATIVE / "corpus.json"
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    corpus["cases"].pop()
    corpus_path.write_text(json.dumps(corpus), encoding="utf-8")

    result = _check(world=world, harbor=harbor, cwd=tmp_path)

    assert result.returncode == 2
    assert "must contain exactly 36 current cases; got 35" in result.stderr


def test_real_checkout_check_requires_distinct_checkouts(tmp_path):
    world, _ = _two_checkouts(tmp_path)

    result = _check(world=world, harbor=world, cwd=tmp_path)

    assert result.returncode == 2
    assert "must be distinct checkouts" in result.stderr


def test_fixture_build_does_not_depend_on_repository_neighbor(tmp_path):
    world, harbor = _two_checkouts(tmp_path)
    isolated = tmp_path / "unrelated-working-directory"
    isolated.mkdir()
    copied_world = tmp_path / "renamed-world-source"
    copied_harbor = tmp_path / "renamed-harbor-consumer"
    shutil.move(world, copied_world)
    shutil.move(harbor, copied_harbor)

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--world-root",
            str(copied_world),
            "--harbor-root",
            str(copied_harbor),
        ],
        cwd=isolated,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
