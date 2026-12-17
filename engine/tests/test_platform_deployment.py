import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

from lifeworld.platform_service.checkpoint import backup_once


def test_install_verified_archive_idempotently_and_refuse_corruption(tmp_path):
    path = Path(__file__).parents[1] / "harbor/scripts/run_platform_deployment.py"
    spec = importlib.util.spec_from_file_location("deployment", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / "source"
    source.mkdir()
    (source / "code.py").write_text("print('owned')\n")
    archive = tmp_path / "runtime.tar.gz"
    subprocess.run(
        ["tar", "--gzip", "-cf", str(archive), "-C", str(source), "."], check=True
    )
    target = tmp_path / "installed"
    deployment = {
        "target": str(target),
        "file": str(archive),
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    module.install_archive(deployment)
    module.install_archive(deployment)
    assert (target / "code.py").read_text() == (source / "code.py").read_text()
    archive.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="pinned digest"):
        module.install_archive({**deployment, "target": str(tmp_path / "corrupted")})
    assert not (tmp_path / "corrupted").exists()
    with pytest.raises(ValueError, match="another deployment"):
        module.install_archive({**deployment, "sha256": "0" * 64})


def test_cold_boot_restores_catalog_reconciles_missing_evidence_and_can_restart(
    tmp_path, monkeypatch
):
    from harbor.content_development.store import DevelopmentStore
    from lifeworld.platform_service import recover

    original = DevelopmentStore(tmp_path / "original")
    spool, state, database = (
        tmp_path / "spool",
        tmp_path / "state",
        tmp_path / "local/db.sqlite3",
    )
    try:
        row = original.create(
            "preview",
            state="completed",
            trial_status="SCORED",
            score=1,
            trial_dir=str(spool / "lost"),
        )
        backup_once(tmp_path / "original/development.sqlite3", tmp_path / "backups")
    finally:
        original.close()
    for key, value in {
        "LIFEWORLD_ARCHIVE_DATABASE": database,
        "LIFEWORLD_DEVELOPMENT_ROOT": state,
        "LIFEWORLD_DB_BACKUP_DIR": tmp_path / "backups",
        "LIFEWORLD_RESOURCE_LEDGER_ROOT": tmp_path / "ledger",
        "LIFEWORLD_TRIAL_SPOOL_ROOT": spool,
        "LIFEWORLD_TRIAL_ARCHIVE_DIR": tmp_path / "cold",
    }.items():
        monkeypatch.setenv(key, str(value))
    recover.main()
    recover.main()
    restored = DevelopmentStore(state)
    try:
        assert restored.get("preview", row["id"])["trial_status"] == "EVIDENCE_FAULTED"
        assert restored.get("preview", row["id"])["score"] is None
        assert restored.get("preview", row["id"])["artifact_recovery_pending"]
        assert not restored.get("preview", row["id"])["cleanup_pending"]
        assert state.joinpath("development.sqlite3").resolve() == database
        assert json.loads(database.with_name("cold-reconciliation.json").read_bytes())[
            "unavailable_evidence_trials"
        ] == [row["id"]]
    finally:
        restored.close()
