import hashlib
import json

import pytest

from lifeworld.task_package.review_assets import materialize_review_source


def source(tmp_path):
    root = tmp_path / "source"
    (root / "review").mkdir(parents=True)
    text = "# Original author task\nPrivate world facts for the reviewer only."
    value = {
        "schema_id": "lifeworld.task-review-source",
        "visibility": "reviewer_only",
        "task_id": "example",
        "task_version": "2.0.0",
        "source_name": "author-spec.md",
        "source_sha256": "a" * 64,
        "markdown": text,
        "markdown_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    (root / "review/task-source.json").write_text(json.dumps(value))
    return root, value


def test_only_engine_gets_the_explicit_review_document(tmp_path):
    root, _ = source(tmp_path)
    # Unexpected files are not swept into a bundle, including accidental secrets.
    (root / "review/unrelated.env").write_text("not part of any artifact")
    engine = tmp_path / "compiled/engine"
    materialize_review_source(root, engine, "example", "2.0.0")
    assert (engine / "review/task-source.json").read_bytes() == (
        root / "review/task-source.json"
    ).read_bytes()
    assert not (engine / "review/unrelated.env").exists()
    assert not (tmp_path / "compiled/agent/review").exists()
    assert not (tmp_path / "compiled/verifier/review").exists()


@pytest.mark.parametrize(
    "change",
    [
        {"task_version": "1.0.0"},
        {"visibility": "agent"},
        {"markdown": "tampered"},
        {"source_sha256": "invalid"},
    ],
)
def test_mismatched_or_tampered_material_is_not_published(tmp_path, change):
    root, value = source(tmp_path)
    value.update(change)
    (root / "review/task-source.json").write_text(json.dumps(value))
    with pytest.raises(ValueError):
        materialize_review_source(root, tmp_path / "engine", "example", "2.0.0")
    assert not (tmp_path / "engine/review/task-source.json").exists()


def test_old_task_without_review_source_remains_supported(tmp_path):
    materialize_review_source(tmp_path, tmp_path / "engine", "old", "1.0.0")
    assert not (tmp_path / "engine").exists()


def test_formal_task_export_preserves_review_without_agent_exposure(tmp_path):
    """Formal materialize seals the reviewer-only source into the Engine bundle only.

    MR5 compiled its Q13 content task for this; content packages are merged
    separately, so the real ResolvedTaskPackage.materialize runs here on a
    stub whose projections are fixed (compilation itself is tested elsewhere).
    """
    from types import SimpleNamespace

    from lifeworld.task_package.compiler import ResolvedTaskPackage

    root = tmp_path / "task"
    (root / "review").mkdir(parents=True)
    markdown = "# 审阅说明\n只给审阅者。"
    review = {
        "schema_id": "lifeworld.task-review-source",
        "visibility": "reviewer_only",
        "task_id": "example",
        "task_version": "2.0.0",
        "source_name": "original.md",
        "source_sha256": "0" * 64,
        "markdown": markdown,
        "markdown_sha256": hashlib.sha256(markdown.encode()).hexdigest(),
    }
    (root / "review/task-source.json").write_text(json.dumps(review, ensure_ascii=False))
    stub = SimpleNamespace(
        root=root,
        task_id="example",
        version="2.0.0",
        verifier={"items": []},
        materialize_assets=lambda engine, agent: None,
        engine_projection=lambda: {"projection": "engine"},
        agent_projection=lambda: {"projection": "agent"},
        verifier_projection=lambda: {"projection": "verifier"},
        lock_projection=lambda: {"projection": "lock"},
    )
    bundles = ResolvedTaskPackage.materialize(stub, tmp_path / "compiled")
    source_bytes = (root / "review/task-source.json").read_bytes()
    assert (bundles.engine / "review/task-source.json").read_bytes() == source_bytes
    assert not (bundles.agent / "review").exists()
    assert not (bundles.verifier / "review").exists()
    agent = json.loads((bundles.agent / "task.json").read_text())
    assert "review" not in agent and "task-review-source" not in json.dumps(agent)
