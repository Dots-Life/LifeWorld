from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.mirror_evaluation_schema import (
    CATALOG_SOURCE,
    FOLLOWUP_SOURCE,
    HARBOR_FOLLOWUP_RELATIVE,
    ARTIFACT_SCHEMA_SOURCE,
    HARBOR_ARTIFACT_SCHEMA_RELATIVE,
    CAPABILITY_CATALOG_SOURCE,
    HARBOR_CAPABILITY_CATALOG_RELATIVE,
    CORPUS_FILES,
    CORPUS_RELATIVE,
    CORPUS_SOURCE,
    HARBOR_CATALOG_RELATIVE,
    HARBOR_SCHEMA_RELATIVE,
    SOURCE,
    TRUTHS_RELATIVE,
    TRUTHS_SOURCE,
    render_harbor_schema,
)


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "mirror_evaluation_schema.py"


def _harbor_root(tmp_path: Path) -> Path:
    root = tmp_path / "dots-harbor"
    (root / HARBOR_SCHEMA_RELATIVE).parent.mkdir(parents=True)
    return root


def _write_current_corpus(harbor_root: Path) -> None:
    """Bring every mirrored artifact but the schema up to date.

    Each test then staleness-checks exactly one artifact, so anything left
    behind here would show up as unrelated noise in the stale list.
    """
    for source_dir, relative in (
        (CORPUS_SOURCE, CORPUS_RELATIVE),
        (TRUTHS_SOURCE, TRUTHS_RELATIVE),
    ):
        for name in CORPUS_FILES:
            destination = harbor_root / relative / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes((source_dir / name).read_bytes())
    (harbor_root / "src/harbor/environments/lifeworld/record_contract.py").write_bytes(
        (ROOT / "lifeworld/verifier/record_contract.py").read_bytes()
    )
    (harbor_root / HARBOR_FOLLOWUP_RELATIVE).write_bytes(FOLLOWUP_SOURCE.read_bytes())
    for source, destination in [
        ("lifeworld/apps/document_evidence.py", "src/harbor/environments/lifeworld/document_evidence.py"),
        ("lifeworld/apps/document_media.py", "src/harbor/environments/lifeworld/document_media.py"),
        ("lifeworld/time_runtime/file_discovery.py", "src/harbor/environments/lifeworld/file_discovery.py"),
    ]:
        (harbor_root / destination).write_bytes((ROOT / source).read_bytes())
    catalog = harbor_root / HARBOR_CATALOG_RELATIVE
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_bytes(CATALOG_SOURCE.read_bytes())
    (harbor_root / HARBOR_ARTIFACT_SCHEMA_RELATIVE).write_bytes(
        ARTIFACT_SCHEMA_SOURCE.read_bytes()
    )
    (harbor_root / HARBOR_CAPABILITY_CATALOG_RELATIVE).write_bytes(
        CAPABILITY_CATALOG_SOURCE.read_bytes()
    )


def test_render_harbor_schema_replaces_only_owned_integration_points():
    rendered = render_harbor_schema(SOURCE.read_text(encoding="utf-8"))

    assert "AppPackageError" not in rendered
    assert "_EVALUATION_ERROR_TYPE: type[ValueError] = ValueError" in rendered
    assert "def evaluation_error_category(error: BaseException) -> str:" in rendered


def test_render_harbor_schema_fails_closed_when_source_contract_drifts():
    with pytest.raises(ValueError, match="AppPackageError import"):
        render_harbor_schema("def _error(message: str) -> AppPackageError:\n    pass\n")


def test_check_reports_drift_without_mutating_destination(tmp_path):
    harbor_root = _harbor_root(tmp_path)
    destination = harbor_root / HARBOR_SCHEMA_RELATIVE
    destination.write_text("# stale\n", encoding="utf-8")
    _write_current_corpus(harbor_root)

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--check",
            "--harbor-root",
            str(harbor_root),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "Harbor evaluation contract mirror is stale: schema" in result.stderr
    assert destination.read_text(encoding="utf-8") == "# stale\n"


def test_check_reports_corpus_drift_without_mutating_destination(tmp_path):
    harbor_root = _harbor_root(tmp_path)
    schema_destination = harbor_root / HARBOR_SCHEMA_RELATIVE
    schema_destination.write_text(
        render_harbor_schema(SOURCE.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    _write_current_corpus(harbor_root)
    corpus_destination = harbor_root / CORPUS_RELATIVE / "corpus.json"
    corpus_destination.write_text("{}\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--check",
            "--harbor-root",
            str(harbor_root),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "stale: corpus/corpus.json" in result.stderr
    assert corpus_destination.read_text(encoding="utf-8") == "{}\n"


def test_check_treats_newline_changes_as_byte_drift(tmp_path):
    harbor_root = _harbor_root(tmp_path)
    schema_destination = harbor_root / HARBOR_SCHEMA_RELATIVE
    schema_destination.write_text(
        render_harbor_schema(SOURCE.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    _write_current_corpus(harbor_root)
    readme_destination = harbor_root / CORPUS_RELATIVE / "README.md"
    original = readme_destination.read_bytes()
    readme_destination.write_bytes(original.replace(b"\n", b"\r\n"))

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--check",
            "--harbor-root",
            str(harbor_root),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "stale: corpus/README.md" in result.stderr
    assert readme_destination.read_bytes() != original


def test_sync_then_check_is_idempotent(tmp_path):
    harbor_root = _harbor_root(tmp_path)

    sync = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--harbor-root",
            str(harbor_root),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    mirrored_paths = [
        harbor_root / HARBOR_SCHEMA_RELATIVE,
        *(harbor_root / CORPUS_RELATIVE / name for name in CORPUS_FILES),
    ]
    first = {path: path.read_bytes() for path in mirrored_paths}
    check = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--check",
            "--harbor-root",
            str(harbor_root),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert "Mirrored Harbor evaluation contract" in sync.stdout
    assert "mirror is current" in check.stdout
    assert {path: path.read_bytes() for path in mirrored_paths} == first
    for name in CORPUS_FILES:
        assert (harbor_root / CORPUS_RELATIVE / name).read_bytes() == (
            CORPUS_SOURCE / name
        ).read_bytes()
