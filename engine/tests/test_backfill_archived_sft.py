"""Explicit archive derivation preserves originals and commit consistency."""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio

SPEC = importlib.util.spec_from_file_location(
    "backfill_archived_sft",
    Path(__file__).parents[1] / "harbor/scripts/backfill_archived_sft.py",
)
assert SPEC is not None and SPEC.loader is not None
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


@pytest.fixture
def owned_archive(tmp_path):
    preview = "preview-1234567890abcdef"
    relative = "group/task/opencode/attempts/attempt-002"
    local, cold = tmp_path / "local", tmp_path / "archive"
    source, target = local / relative, cold / relative
    source.mkdir(parents=True)
    (target / "sidecar").mkdir(parents=True)
    (target / "sft").mkdir()
    config = {
        "trial_name": preview,
        "artifact_subdir": relative,
        "trials_dir": str(local),
    }
    result = {
        "trial_name": preview,
        "config": {**config, "environment": {"runtime": True}},
        "finished_at": "2026-11-13T00:00:00Z",
        "status": "SCORED",
        "agent_info": {"name": "opencode"},
        "verifier_result": {
            "rewards": {"reward": 1.0},
            "score_breakdown": {"valid": True},
        },
    }
    (target / "result.json").write_text(json.dumps(result))
    (target / "config.json").write_text(json.dumps(config))
    (target / "sidecar/manifest.json").write_text(json.dumps({"trial": preview}))
    (target / "sidecar/agent.jsonl").write_text('{"original":"unaltered"}\n')
    (target / "sft/state.json").write_text(
        json.dumps({"status": "skipped", "reason": "archived_attempt"})
    )
    manifest = {
        "trial_id": preview,
        "source": str(source),
        "committed_at": 1,
        "terminal_record": {
            "state": "completed",
            "cleanup_pending": False,
            "infra_retry_pending": False,
        },
        "files": helper.inventory(target),
    }
    (target / "archive-manifest.json").write_text(json.dumps(manifest))
    (source / ".artifact-archive.json").write_text(
        json.dumps(
            {"trial_id": preview, "source": str(source), "destination": str(target)}
        )
    )
    row = {
        "id": preview,
        "state": "completed",
        "execution_mode": "agent",
        "artifact_subdir": relative,
        "artifact_spool_dir": str(source),
        "trial_dir": str(target),
        "artifact_archive_status": "committed",
    }
    db = tmp_path / "development.sqlite3"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE records(kind TEXT, id TEXT, payload TEXT)")
        connection.execute(
            "INSERT INTO records VALUES ('preview',?,?)", (preview, json.dumps(row))
        )
    return (
        {
            "database": db,
            "preview_id": preview,
            "local_root": local,
            "archive_root": cold,
            "engine_root": tmp_path / "engine",
            "template": {"stages": {"critic": False}},
            "work_root": tmp_path / "work",
        },
        row,
        source,
        target,
    )


async def generated(stage, *_):
    from harbor.content_development.sft_postprocess import eligibility

    assert eligibility(stage) is None
    (stage / "sft").mkdir()
    (stage / "sft/state.json").write_text('{"status":"complete"}')
    (stage / "sft/review.html").write_text("derived review")


async def test_dry_run_preserves_manifest_and_does_not_generate(
    owned_archive, monkeypatch
):
    args, _row, _source, target = owned_archive
    before = (target / "archive-manifest.json").read_bytes()

    async def forbidden(*_):
        pytest.fail("dry run executed postprocessing")

    monkeypatch.setattr(helper, "generate", forbidden)
    result = await helper.backfill(**args)
    assert result["status"] == "eligible"
    assert (target / "archive-manifest.json").read_bytes() == before
    assert not args["work_root"].exists()


async def test_backfill_changes_only_derived_sft_and_reseals(
    owned_archive, monkeypatch
):
    args, row, source, target = owned_archive
    before, _ = helper.verify_archive(row, source, target)
    old_state = (target / "sft/state.json").read_bytes()
    db_before = args["database"].read_bytes()
    monkeypatch.setattr(helper, "generate", generated)
    assert (await helper.backfill(**args, apply=True))["status"] == "complete"
    after, _ = helper.verify_archive(row, source, target)
    assert {k: v for k, v in after["files"].items() if not k.startswith("sft/")} == {
        k: v for k, v in before["files"].items() if not k.startswith("sft/")
    }
    assert after["terminal_record"] == before["terminal_record"]
    assert (target / "sft/backfill/original-state.json").read_bytes() == old_state
    assert args["database"].read_bytes() == db_before
    assert (await helper.backfill(**args, apply=True))["status"] == "already_complete"


async def test_mutated_input_is_not_published(owned_archive, monkeypatch):
    args, row, source, target = owned_archive
    before = (target / "archive-manifest.json").read_bytes()

    async def mutate(stage, *_):
        await generated(stage)
        (stage / "result.json").write_text("changed")

    monkeypatch.setattr(helper, "generate", mutate)
    with pytest.raises(ValueError, match="immutable staged input"):
        await helper.backfill(**args, apply=True)
    assert (target / "archive-manifest.json").read_bytes() == before
    helper.verify_archive(row, source, target)


async def test_failed_manifest_commit_restores_old_sft(owned_archive, monkeypatch):
    args, row, source, target = owned_archive
    before = (target / "archive-manifest.json").read_bytes()
    monkeypatch.setattr(helper, "generate", generated)
    copy = helper.copy_verified

    def reject_commit(source, destination):
        if destination == target / "archive-manifest.json":
            raise OSError("injected publication failure")
        return copy(source, destination)

    monkeypatch.setattr(helper, "copy_verified", reject_commit)
    with pytest.raises(OSError, match="publication failure"):
        await helper.backfill(**args, apply=True)
    assert (target / "archive-manifest.json").read_bytes() == before
    assert helper.read_state(target)["reason"] == "archived_attempt"
    helper.verify_archive(row, source, target)


async def test_critic_and_mismatched_originals_fail_closed(owned_archive):
    args, _row, _source, target = owned_archive
    with pytest.raises(ValueError, match="disabled Critic"):
        await helper.backfill(**{**args, "template": {"stages": {"critic": True}}})
    (target / "sidecar/agent.jsonl").write_text("changed")
    with pytest.raises(ValueError, match="committed file inventory"):
        await helper.backfill(**args)


async def test_unowned_archive_is_rejected_before_processing(owned_archive):
    args, _, source, _ = owned_archive
    (source / ".artifact-archive.json").write_text("{}")
    with pytest.raises(ValueError, match="pointer identity"):
        await helper.backfill(**args)


@pytest.mark.parametrize("manifest_committed", [False, True])
async def test_interrupted_publication_recovers_at_manifest_commit_point(
    owned_archive, monkeypatch, manifest_committed
):
    args, row, source, target = owned_archive
    monkeypatch.setattr(helper, "generate", generated)
    await helper.backfill(**args, apply=True)
    transaction = helper.transaction_directory(target, row["id"])
    journal = json.loads((transaction / "journal.json").read_bytes())
    journal["phase"] = "prepared"
    helper._json(transaction / "journal.json", journal)
    if not manifest_committed:
        (target / "archive-manifest.json").write_bytes(
            (transaction / "original-manifest.json").read_bytes()
        )
    with helper.archive_owner(source, target):
        helper.recover_publication(row, source, target)
    helper.verify_archive(row, source, target)
    assert helper.read_state(target)["status"] == (
        "complete" if manifest_committed else "skipped"
    )
    journal = json.loads((transaction / "journal.json").read_bytes())
    assert journal["phase"] == ("committed" if manifest_committed else "rolled_back")


async def test_real_postprocessor_queue_finishes_before_publication(owned_archive):
    args, row, source, target = owned_archive
    engine = args["engine_root"]
    (engine / "harbor/scripts").mkdir(parents=True)
    script = engine / "postprocess_experiment.sh"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib,sys\n"
        "run=pathlib.Path(sys.argv[sys.argv.index('--output')+1])\n"
        "target=run/'delivery/raw_data/text/part-00000.jsonl'\n"
        "target.parent.mkdir(parents=True)\n"
        "target.write_text('{\"fixture\":true}\\n')\n"
    )
    script.chmod(0o700)
    (engine / "harbor/scripts/build_trial_review.py").write_text(
        "import pathlib,sys\n"
        "pathlib.Path(sys.argv[2]).write_text('derived fixture review')\n"
        "print('{\"samples\":1}')\n"
    )
    args["template"]["python"] = sys.executable
    response = await helper.backfill(**args, apply=True)
    assert response["status"] == "complete"
    state = helper.read_state(target)
    assert state["status"] == "complete" and state["review"]["status"] == "complete"
    assert state["outputs"] == ["run/delivery/raw_data/text/part-00000.jsonl"]
    assert (target / "sft/review.html").read_text() == "derived fixture review"
    helper.verify_archive(row, source, target)
