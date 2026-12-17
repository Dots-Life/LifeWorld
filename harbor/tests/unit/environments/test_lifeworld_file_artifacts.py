"""Real filesystem reads with explicit unit-only model stubs; no cloud resources."""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from harbor.environments.lifeworld.artifact_schema import validate_artifacts
from harbor.environments.lifeworld.evaluation_schema import validate_evaluation
from harbor.environments.lifeworld.file_artifacts import (
    ArtifactEvidence,
    ArtifactSnapshotError,
    ArtifactSnapshots,
    GUEST_READER,
    _extract,
    require_extractors,
)
from harbor.environments.lifeworld.truth_catalog import current_verifier_truth_catalog
from harbor.environments.lifeworld.verifier import LifeWorldTaskVerifier


def spec(name="report", fmt="text", initial="absent"):
    return {
        "id": name,
        "target": {"root": "documents", "path": name + "." + fmt},
        "format": fmt,
        "initial_state": initial,
    }


def truth(name, file, view, **selector):
    return {
        "id": name,
        "artifact": {"id": file, "view": view, **selector},
        "required": False,
    }


def binary(name, points, condition):
    return {"id": name, "method": "binary", "points": points, "condition": condition}


def eq(name, value):
    return {"op": "eq", "args": [{"truth": name}, {"literal": value}]}


def evaluation(specs, truths, items):
    maximum = sum(i["points"] for i in items)
    return {
        "schema_id": "lifeworld.verifier-evaluation",
        "artifacts": specs,
        "truths": truths,
        "components": [{"id": "deliverables", "maximum": maximum, "items": items}],
        "rules": [],
        "aggregation": {
            "component_method": "sum",
            "rule_order": "declared",
            "normalization": {"method": "divide", "divisor": maximum, "clamp": [0, 1]},
        },
    }


def judge_item(points=100):
    return {
        "id": "quality",
        "method": "llm_judge",
        "points": points,
        "evidence_truths": ["contents"],
        "grounding_truths": ["contents"],
        "rubric": [
            {
                "id": "correct",
                "max_points": points,
                "instruction": "Assess the submitted care plan itself.",
            }
        ],
    }


class InspectingJudge:
    def __init__(self, expected):
        self.expected = expected
        self.calls = 0
        self.items = []

    def judge(self, *, item, evidence):
        assert evidence == {"contents": self.expected}
        self.calls += 1
        self.items.append(item)
        return {
            "criteria": [
                {
                    "id": "correct",
                    "score": item["points"] * 0.8,
                    "reason": "Unit fixture: checked actual captured text.",
                    "evidence_refs": ["contents"],
                }
            ],
            "overall_reason": "Explicit unit judgement.",
            "audit": {"model": "unit-only"},
        }


def reader(path, maximum):
    response = subprocess.run(
        ["/usr/bin/python3", "-I", "-c", GUEST_READER, str(path), str(maximum)],
        capture_output=True,
        check=True,
        timeout=5,
    )
    return json.loads(response.stdout)


def snapshots(tmp_path, specs):
    guest = tmp_path / "guest"
    guest.mkdir(exist_ok=True)

    async def capture(path, maximum):
        local = guest / Path(path).name
        return await asyncio.to_thread(reader, local, maximum)

    return guest, ArtifactSnapshots(
        specs=specs,
        directory=tmp_path / "file-artifacts",
        persona_user="user",
        capture=capture,
    )


def score(tmp_path, declaration, judge=None, task_instruction=""):
    return LifeWorldTaskVerifier(
        task_id="files",
        evaluation=declaration,
        evidence={
            "components": {"failure_count": 0, "active_count": 0, "failures": []}
        },
        agent_dir=tmp_path / "agent",
        native_input_path=tmp_path / "message-delivery.json",
        judge=judge,
        task_instruction=task_instruction,
    ).evaluate()


@pytest.mark.asyncio
async def test_existing_json_and_new_report_score_from_frozen_files(tmp_path):
    specs = [spec("budget", "json", "present"), spec()]
    guest, collector = snapshots(tmp_path, specs)
    (guest / "budget.json").write_text('{"total": 10}')
    await collector.collect("initial")
    (guest / "budget.json").write_text('{"total": 30}')
    (guest / "report.text").write_text("Care plan: budget 30; follow up tomorrow.")
    await collector.collect("final")
    # A delayed write cannot replace the final cut or become the judge input.
    (guest / "report.text").write_text("tampered after terminal")
    await collector.collect("final")
    model = InspectingJudge("Care plan: budget 30; follow up tomorrow.")
    declaration = evaluation(
        specs,
        [
            truth("changed", "budget", "changed"),
            truth("total", "budget", "json_value", pointer="/total"),
            truth("contents", "report", "text"),
        ],
        [
            binary("modified", 25, eq("changed", True)),
            binary("amount", 25, eq("total", 30)),
            judge_item(50),
        ],
    )
    reward, card = score(
        tmp_path,
        declaration,
        model,
        task_instruction="Create a care plan with the current budget and follow-up.",
    )
    assert card["failures"] == []
    assert card["total"] == 90
    assert reward["reward"] == 0.9
    assert model.calls == 1
    assert model.items[0]["judge_context"]["task"]["instruction"].startswith(
        "Create a care plan"
    )
    assert (
        model.items[0]["judge_context"]["evidence"]["contents"]["evidence_class"]
        == "submitted_artifact"
    )
    assert (
        model.items[0]["judge_context"]["evidence"]["contents"]["semantic"]["kind"]
        == "submitted_artifact"
    )
    assert card["aggregation"]["outcome_ratio"] is None
    assert (
        "outcome_capped_maximum" not in card["components"]["deliverables"]["items"][-1]
    )
    assert (
        card["truth_extraction"][0]["source_evidence"]["initial_sha256"]
        != card["truth_extraction"][0]["source_evidence"]["sha256"]
    )


@pytest.mark.asyncio
async def test_pure_file_judge_needs_no_final_message_or_business_outcome(tmp_path):
    guest, collector = snapshots(tmp_path, [spec()])
    await collector.collect("initial")
    (guest / "report.text").write_text("Complete submitted plan")
    await collector.collect("final")
    model = InspectingJudge("Complete submitted plan")
    item = judge_item()
    item.pop("grounding_truths")
    reward, card = score(
        tmp_path,
        evaluation([spec()], [truth("contents", "report", "text")], [item]),
        model,
    )
    assert reward["reward"] == 0.8
    assert card["valid"] is True
    assert model.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, b"not JSON", b'{"x":1,"x":2}', b"\xff"])
async def test_missing_or_invalid_submission_is_zero_not_infrastructure_fault(
    tmp_path, content
):
    specs = [spec("report", "json")]
    guest, collector = snapshots(tmp_path, specs)
    await collector.collect("initial")
    if content is not None:
        (guest / "report.json").write_bytes(content)
    await collector.collect("final")
    model = InspectingJudge("must never be called")
    declaration = evaluation(
        specs, [truth("contents", "report", "text")], [judge_item()]
    )
    reward, card = score(tmp_path, declaration, model)
    assert reward["reward"] == 0
    assert card["valid"] is True
    assert model.calls == 0


@pytest.mark.asyncio
async def test_missing_controller_manifest_is_fault_even_for_optional_truth(tmp_path):
    declaration = evaluation(
        [spec()],
        [truth("exists", "report", "exists")],
        [binary("present", 100, eq("exists", True))],
    )
    reward, card = score(tmp_path, declaration)
    assert reward is None
    assert card["status"] == "EVALUATOR_FAULTED"
    assert any(f["code"] == "artifact_snapshot_invalid" for f in card["failures"])


@pytest.mark.asyncio
async def test_archived_bytes_are_verified_before_judging(tmp_path):
    guest, collector = snapshots(tmp_path, [spec()])
    await collector.collect("initial")
    (guest / "report.text").write_text("actual text")
    await collector.collect("final")
    next((tmp_path / "file-artifacts/blobs").iterdir()).write_bytes(b"changed")
    with pytest.raises(ArtifactSnapshotError, match="changed after collection"):
        ArtifactEvidence([spec()], tmp_path / "file-artifacts")


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,exists", [("present", False), ("absent", True)])
async def test_initial_state_mismatch_is_setup_error(tmp_path, initial, exists):
    guest, collector = snapshots(tmp_path, [spec(initial=initial)])
    if exists:
        (guest / "report.text").write_text("unexpected preexisting answer")
    with pytest.raises(ArtifactSnapshotError, match="task setup is invalid"):
        await collector.collect("initial")


@pytest.mark.parametrize(
    "kind", ["symlink", "parent_symlink", "fifo", "directory", "too_large"]
)
def test_guest_snapshot_never_follows_links_or_reads_special_files(tmp_path, kind):
    target = tmp_path / "file"
    if kind == "symlink":
        target.symlink_to("/etc/passwd")
    elif kind == "parent_symlink":
        target.symlink_to("/etc", target_is_directory=True)
        target /= "passwd"
    elif kind == "fifo":
        os.mkfifo(target)
    elif kind == "directory":
        target.mkdir()
    else:
        target.write_bytes(b"123456789")
    result = reader(target, 4)
    assert result["status"] in {"unsafe_path", "not_regular", "too_large"}
    assert result["data"] is None


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd", "../secret", "x/../a", "x//y", ".ssh/key", "x\nname", "x\\y"],
)
def test_authoring_rejects_paths_outside_visible_persona_files(path):
    file = spec()
    file["target"]["path"] = path
    with pytest.raises(ValueError):
        validate_artifacts([file])


def test_csv_and_json_scalar_views(tmp_path):
    csv_spec = validate_artifacts([spec("table", "csv")])[0]
    assert _extract(b"name,total\ncare,30\n", csv_spec)["csv"][0]["total"] == "30"
    with pytest.raises(ValueError, match="unique"):
        _extract(b"name,name\nx,y\n", csv_spec)
    with pytest.raises(ValueError, match="header width"):
        _extract(b"name,total\nx,y,z\n", csv_spec)


def pdf_bytes(text):
    stream = f"BT /F1 12 Tf 40 750 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    data = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(
        f"{offset:010d} 00000 n \n".encode() for offset in offsets
    )
    return (
        data
        + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )


@pytest.mark.asyncio
async def test_real_pdf_bytes_are_extracted_for_rules_and_judge(tmp_path):
    specs = [spec("report", "pdf")]
    guest, collector = snapshots(tmp_path, specs)
    await collector.collect("initial")
    (guest / "report.pdf").write_bytes(pdf_bytes("Care plan budget 30"))
    await collector.collect("final")
    evidence = ArtifactEvidence(specs, tmp_path / "file-artifacts")
    text, source = evidence.resolve({"id": "report", "view": "text", "phase": "final"})
    assert "Care plan budget 30" in text
    assert source["format"] == "pdf"
    model = InspectingJudge(text)
    declaration = evaluation(
        specs,
        [truth("contents", "report", "text"), truth("pages", "report", "page_count")],
        [binary("one_page", 20, eq("pages", 1)), judge_item(80)],
    )
    reward, card = score(tmp_path, declaration, model)
    assert reward["reward"] == 0.84
    assert card["failures"] == []


def test_pdf_dependency_failure_is_explicit(monkeypatch):
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda _: None)
    with pytest.raises(ArtifactSnapshotError, match="pypdf==5.9.0"):
        require_extractors([spec(fmt="pdf")])


@pytest.mark.parametrize(
    "selector",
    [
        {"id": "ghost", "view": "text"},
        {"id": "report", "view": "execute"},
        {"id": "report", "view": "text", "pointer": "/a"},
        {"id": "report", "view": "json_value", "pointer": "/a"},
    ],
)
def test_file_selectors_fail_closed(selector):
    declaration = evaluation(
        [spec()],
        [{"id": "contents", "artifact": selector, "required": False}],
        [judge_item()],
    )
    with pytest.raises(ValueError):
        validate_evaluation(declaration, catalog=current_verifier_truth_catalog())


def test_task_can_judge_world_evidence_without_a_final_message(tmp_path):
    item = judge_item()
    item.pop("grounding_truths")
    declaration = evaluation(
        [],
        [{"id": "contents", "truth_ref": "world.elapsed_sec", "required": False}],
        [item],
    )
    model = InspectingJudge(120)
    reward, card = LifeWorldTaskVerifier(
        task_id="files",
        evaluation=declaration,
        evidence={
            "world_sec": 120,
            "elapsed_sec": 120,
            "components": {"failure_count": 0, "active_count": 0, "failures": []},
        },
        agent_dir=tmp_path,
        native_input_path=tmp_path / "message-delivery.json",
        judge=model,
    ).evaluate()
    assert reward["reward"] == 0.8
    assert card["failures"] == []


@pytest.mark.asyncio
async def test_environment_captures_files_before_scoring_and_only_once(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
    from harbor.models.trial.paths import TrialPaths

    specs = [spec()]
    declaration = evaluation(
        specs,
        [truth("exists", "report", "exists")],
        [binary("file_present", 100, eq("exists", True))],
    )
    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "verifier").mkdir()
    (root / "verifier/task.json").write_text(
        json.dumps({"task_id": "files", "evaluation": {"evaluation": declaration}})
    )
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment.environment_dir = root / "environment"
    environment.trial_paths = TrialPaths(tmp_path / "trial")
    environment._native = None
    environment._cua_user = "user"

    async def capture(path, maximum):
        assert path == "/home/user/Documents/report.text"
        return reader(tmp_path / "report.text", maximum)

    async def discover(path, policy):
        return dict(
            status="missing",
            files=[],
            directory_count=0,
            entry_count=0,
            total_bytes=0,
            error=None,
        )

    environment._persona_transfer = SimpleNamespace(
        snapshot_file=capture, discover_files=discover
    )
    environment._file_artifacts = None
    environment._evidence_high_water = None
    engine_evidence = environment.trial_paths.verifier_dir / "evidence.json"
    environment._collect_engine_artifacts = AsyncMock(
        return_value={"evidence": engine_evidence}
    )
    environment._judge_model_service = None
    await environment._prepare_file_artifacts()
    (tmp_path / "report.text").write_text("generated by the operator")
    await environment.freeze_evidence_high_water()
    engine_evidence.write_text(
        json.dumps(
            {"components": {"failure_count": 0, "active_count": 0, "failures": []}}
        )
    )
    (tmp_path / "report.text").unlink()
    await environment.freeze_evidence_high_water()
    environment._collect_engine_artifacts.assert_awaited_once()
    result = await environment.verify(
        task=SimpleNamespace(paths=SimpleNamespace(task_dir=root)),
        trial_paths=environment.trial_paths,
    )
    assert result.rewards["reward"] == 1
    assert result.score_breakdown["failures"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["status", "extraction"])
async def test_malformed_or_changed_derived_evidence_cannot_publish_reward(
    tmp_path, mutation
):
    guest, collector = snapshots(tmp_path, [spec()])
    await collector.collect("initial")
    (guest / "report.text").write_text("original")
    await collector.collect("final")
    path = tmp_path / "file-artifacts/final.json"
    manifest = json.loads(path.read_text())
    if mutation == "status":
        manifest["records"][0]["status"] = "invented"
    else:
        manifest["records"][0]["extracted"]["text"] = "rewritten evidence"
    path.write_text(json.dumps(manifest))
    reward, card = score(
        tmp_path,
        evaluation(
            [spec()],
            [truth("exists", "report", "exists")],
            [binary("present", 100, eq("exists", True))],
        ),
    )
    assert reward is None
    assert card["status"] == "EVALUATOR_FAULTED"
