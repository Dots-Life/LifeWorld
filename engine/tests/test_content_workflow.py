from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import harbor.scripts.content_workflow as workflow
from harbor.scripts.content_workflow import (
    CANDIDATE_PREFIX,
    Package,
    WorkflowError,
    _candidate_archive,
    _stage_task,
    _validate_approval,
    _write_inbox_zip,
    discover_packages,
)
from lifeworld.plugins.packaging import directory_digest
from lifeworld.task_package.requirements import (
    actor_policy_digest,
    digest,
    projection,
    validate_bindings,
)


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def archive_with_release(content: bytes, release_id: str) -> bytes:
    members, manifest = workflow._canonical_members(content)
    manifest["release_id"] = release_id
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in sorted(members.items()):
            bundle.writestr(
                name,
                (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
                if name.endswith(("worldengine.json", "package.json", "task.json"))
                and name.count("/") <= 1
                else data,
            )
    return output.getvalue()


def test_inbox_can_resume_after_platform_canonicalizes_release_id(
    tmp_path: Path, monkeypatch
) -> None:
    inbox = tmp_path / "inbox"
    monkeypatch.setattr(workflow, "INBOX", inbox)
    original = b"original candidate zip"
    path = inbox / "alice/example.zip"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"canonical accepted zip")
    write_json(
        path.with_name(path.name + ".result.json"),
        {
            "filename": path.name,
            "status": "accepted",
            "source_digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            "original_source_digest": hashlib.sha256(original).hexdigest(),
        },
    )

    assert _write_inbox_zip("alice", path.name, original) == path
    assert path.read_bytes() == b"canonical accepted zip"


def test_task_inbox_resume_accepts_legacy_canonical_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    inbox = tmp_path / "inbox"
    monkeypatch.setattr(workflow, "INBOX", inbox)
    original = b"original candidate task"
    path = inbox / "alice/example-task.zip"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"canonical accepted task")
    write_json(
        path.with_name(path.name + ".result.json"),
        {
            "filename": path.name,
            "status": "accepted",
            "delivery_kind": "task",
            "task_upload_id": "task-upload-1",
            "source_digest": hashlib.sha256(path.read_bytes()).hexdigest(),
        },
    )

    assert _write_inbox_zip("alice", path.name, original) == path
    assert (
        workflow._wait_receipt(path, hashlib.sha256(original).hexdigest(), 0.01)[
            "task_upload_id"
        ]
        == "task-upload-1"
    )


def rejection_receipt(path: Path) -> dict:
    info = path.stat()
    return {
        "filename": path.name,
        "author": path.parent.name,
        "signature": {
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
            "inode": info.st_ino,
        },
        "status": "rejected",
        "source_digest": None,
        "error": "source archive exceeds its upload budget",
    }


def test_inbox_reports_matching_pre_digest_rejection_immediately(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "example.zip"
    path.write_bytes(b"submitted archive")
    write_json(path.with_name(path.name + ".result.json"), rejection_receipt(path))
    monkeypatch.setattr(
        workflow.time, "sleep", lambda _: pytest.fail("rejection must not wait")
    )
    with pytest.raises(WorkflowError, match="source archive exceeds its upload budget"):
        workflow._wait_receipt(path, hashlib.sha256(path.read_bytes()).hexdigest(), 1)


@pytest.mark.parametrize(
    "mismatch",
    [
        "filename",
        "author",
        "old_signature",
        "missing_signature",
        "digest",
        "receipt_digest",
        "waiting",
    ],
)
def test_inbox_does_not_attribute_unproven_rejection(
    tmp_path: Path, monkeypatch, mismatch: str
) -> None:
    path = tmp_path / "example.zip"
    path.write_bytes(b"submitted archive")
    receipt = rejection_receipt(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if mismatch in {"filename", "author"}:
        receipt[mismatch] = "another-submission"
    elif mismatch == "old_signature":
        receipt["signature"]["inode"] += 1
    elif mismatch == "missing_signature":
        del receipt["signature"]
    elif mismatch == "digest":
        digest = hashlib.sha256(b"another archive").hexdigest()
    elif mismatch == "receipt_digest":
        receipt["source_digest"] = hashlib.sha256(b"another archive").hexdigest()
    else:
        receipt["status"] = "waiting"
    write_json(path.with_name(path.name + ".result.json"), receipt)
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(workflow.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(workflow.time, "sleep", lambda _: None)
    if mismatch != "digest":
        monkeypatch.setattr(
            workflow.hashlib,
            "file_digest",
            lambda *args: pytest.fail("unmatched receipt must not hash the archive"),
        )
    with pytest.raises(TimeoutError, match="waiting for inbox receipt"):
        workflow._wait_receipt(path, digest, 1)


def test_discover_all_core_package_types(tmp_path: Path) -> None:
    task = tmp_path / "task/example"
    write_json(
        task / "task.json",
        {
            "schema_id": "lifeworld.task-package",
            "task_id": "example",
            "release_id": "example-v1.0.0",
            "version": "1.0.0",
        },
    )
    app = tmp_path / "app/example/1.0.0"
    write_json(
        app / "worldengine.json",
        {
            "schema_id": "lifeworld.python-package",
            "kind": "app",
            "package_id": "example-app",
            "release_id": "example-app-v1.0.0",
            "version": "1.0.0",
            "app": "app.json",
        },
    )
    write_json(app / "app.json", {"app_id": "exampleapp", "version": "1.0.0"})
    persona = tmp_path / "persona/example/persona-example-v1.0.0"
    write_json(
        persona / "package.json",
        {
            "schema_id": "lifeworld.persona-package",
            "package_id": "example",
            "release_id": "persona-example-v1.0.0",
            "version": "1.0.0",
        },
    )
    world = tmp_path / "world/example/1.0.0"
    write_json(
        world / "package.json",
        {
            "schema_id": "lifeworld.world-package",
            "package_id": "example",
            "version": "1.0.0",
        },
    )
    geography = tmp_path / "geography/example/1.0.0"
    write_json(
        geography / "package.json",
        {
            "schema_id": "lifeworld.geography-package",
            "package_id": "example",
            "version": "1.0.0",
        },
    )
    packages = discover_packages(tmp_path)
    assert {row.kind for row in packages} == {
        "app",
        "geography",
        "persona",
        "task",
        "world",
    }
    assert next(row for row in packages if row.kind == "app").ref == (
        "app://exampleapp@1.0.0"
    )


def test_candidate_may_contain_only_one_non_task_package(tmp_path: Path) -> None:
    app = tmp_path / "app/only/1.0.0"
    write_json(
        app / "worldengine.json",
        {
            "schema_id": "lifeworld.python-package",
            "kind": "app",
            "package_id": "only",
            "release_id": "only-v1.0.0",
            "version": "1.0.0",
            "app": "app.json",
        },
    )
    write_json(app / "app.json", {"app_id": "only", "version": "1.0.0"})
    packages = discover_packages(tmp_path)
    assert [(row.kind, row.package_id) for row in packages] == [("app", "only")]


@pytest.mark.parametrize("kind", ["app", "organization"])
def test_distribution_identity_does_not_rename_candidate_component(tmp_path: Path, kind: str) -> None:
    root = tmp_path / kind / "component" / "1.0.0"
    field = "app_id" if kind == "app" else "package_id"
    write_json(root / f"{kind}.json", {field: "component", "version": "1.0.0"})
    write_json(root / "worldengine.json", {
        "schema_id": "lifeworld.python-package", "kind": kind,
        "package_id": "publisher-distribution", "release_id": "publisher-v1.0.0",
        "version": "1.0.0", kind: f"{kind}.json",
    })
    package = discover_packages(tmp_path)[0]
    assert package.package_id == "publisher-distribution"
    assert package.ref == f"{kind}://component@1.0.0"
    assert package.registry_path == f"{kind}/component/1.0.0"
    task_root = tmp_path / "task/example"
    write_json(task_root / "task.json", {})
    task = Package("task", "example", "1.0.0", "example-v1", "task://example@example-v1",
                   task_root, task_root / "task.json", "", directory_digest(task_root))
    manifest = {"packages": [package.projection(tmp_path)]}
    archive = _candidate_archive(task, {}, [package], manifest)
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        embedded = json.loads(bundle.read(
            f"{CANDIDATE_PREFIX}/registry/{kind}/component/1.0.0/worldengine.json"))
    assert embedded["package_id"] == "publisher-distribution"


def test_account_release_snapshots_are_not_active_packages(tmp_path: Path) -> None:
    active = tmp_path / "app/active/1.0.0"
    write_json(
        active / "worldengine.json",
        {
            "schema_id": "lifeworld.python-package",
            "kind": "app",
            "package_id": "active",
            "release_id": "active-v1.0.0",
            "version": "1.0.0",
            "app": "app.json",
        },
    )
    write_json(active / "app.json", {"app_id": "active", "version": "1.0.0"})
    snapshot = tmp_path / "releases/old/app/archived/1.0.0"
    write_json(
        snapshot / "worldengine.json",
        {
            "schema_id": "lifeworld.python-package",
            "kind": "app",
            "package_id": "archived",
            "release_id": "archived-v1.0.0",
            "version": "1.0.0",
            "app": "app.json",
        },
    )
    write_json(snapshot / "app.json", {"app_id": "archived", "version": "1.0.0"})

    packages = discover_packages(tmp_path)

    assert [(row.kind, row.package_id) for row in packages] == [("app", "active")]


@pytest.mark.parametrize("kind", ["app", "organization", "persona", "task"])
def test_submit_accepts_a_candidate_with_exactly_one_package(
    tmp_path: Path, monkeypatch, kind: str
) -> None:
    package_root = tmp_path / kind / "only"
    if kind == "task":
        write_json(
            package_root / "task.json",
            {
                "schema_id": "lifeworld.task-package",
                "task_id": "only-task",
                "release_id": "only-task-v1.0.0",
                "version": "1.0.0",
            },
        )
    elif kind == "persona":
        write_json(
            package_root / "package.json",
            {
                "schema_id": "lifeworld.persona-package",
                "package_id": "only-persona",
                "release_id": "only-persona-v1.0.0",
                "version": "1.0.0",
            },
        )
    else:
        write_json(
            package_root / "worldengine.json",
            {
                "schema_id": "lifeworld.python-package",
                "kind": kind,
                "package_id": f"only-{kind}",
                "release_id": f"only-{kind}-v1.0.0",
                "version": "1.0.0",
                kind: f"{kind}.json",
            },
        )
        if kind == "app":
            write_json(
                package_root / "app.json",
                {"app_id": "only-app", "version": "1.0.0"},
            )
        else:
            write_json(
                package_root / "organization.json",
                {"package_id": "only-organization", "version": "1.0.0"},
            )
    packages = discover_packages(tmp_path)
    package = packages[0]
    expected_prefix = (
        package.package_id if kind == "task" else f"{package.kind}-{package.package_id}"
    )
    inbox = tmp_path / "inbox"
    runs = tmp_path / "runs"
    monkeypatch.setattr(workflow, "INBOX", inbox)
    monkeypatch.setattr(workflow, "RUNS", runs)
    canonical_release = package.release_id + "-platform"

    class FakeClient:
        def download(self, _path):
            return archive_with_release(
                workflow.package_archive(package), canonical_release
            )

        def call(self, path):
            assert path == "/api/development/personas"
            return {
                "personas": [
                    {
                        "id": "persona-upload-only",
                        "ref": (f"persona://{package.package_id}@{canonical_release}"),
                        "release_id": canonical_release,
                        "package_id": package.package_id,
                        "version": package.version,
                        "content_digest": "persona-content",
                        "source_tree_digest": "sha256:persona-content",
                    }
                ]
            }

    client = FakeClient()
    monkeypatch.setattr(
        workflow,
        "_platform",
        lambda args: (client, args.account, {}),
    )

    def accepted(path: Path, digest: str, timeout: float) -> dict:
        if kind == "task":
            return {
                "status": "accepted",
                "source_digest": digest,
                "task_upload_id": "task-upload-only",
            }
        if kind == "persona":
            return {
                "status": "accepted",
                "source_digest": digest,
                "persona_upload_id": "persona-upload-only",
                "release_id": package.release_id,
                "content_digest": package.content_digest.removeprefix("sha256:"),
            }
        return {
            "status": "accepted",
            "source_digest": digest,
            "build_id": "build-only",
        }

    monkeypatch.setattr(workflow, "_wait_receipt", accepted)
    monkeypatch.setattr(
        workflow,
        "_wait_build",
        lambda client, build_id, timeout: {
            "id": build_id,
            "package_id": package.package_id,
            "release_id": canonical_release,
            "package_kind": package.kind,
            "package_version": package.version,
            "source_tree_digest": package.content_digest,
            "original_source_digest": hashlib.sha256(
                workflow.package_archive(package)
            ).hexdigest(),
        },
    )
    result = workflow.submit(
        SimpleNamespace(
            source_dir=tmp_path,
            task=None,
            account="single-content",
            name=None,
            timeout=10,
        )
    )
    receipt = json.loads(Path(result["receipt"]).read_text())
    assert result["candidate"].startswith(expected_prefix + "-")
    assert len(receipt["candidate_manifest"]["packages"]) == 1
    assert receipt["candidate_manifest"]["packages"][0]["kind"] == kind
    task_projection = (
        receipt["candidate_manifest"]["packages"][0] if kind == "task" else None
    )
    assert receipt["candidate_manifest"]["task"] == task_projection


def test_candidate_archive_contains_task_and_registry(tmp_path: Path) -> None:
    task_root = tmp_path / "task"
    write_json(
        task_root / "task.json",
        {"schema_id": "lifeworld.task-package", "task_id": "task"},
    )
    (task_root / "instruction.md").write_text("Do the task.\n")
    world_root = tmp_path / "world/example/1.0.0"
    world_root.mkdir(parents=True)
    (world_root / "package.json").write_text(
        '{"schema_id":"lifeworld.world-package"}\n'
    )
    task = Package(
        kind="task",
        package_id="task",
        version="1.0.0",
        release_id="task-v1.0.0",
        ref="task://task@task-v1.0.0",
        root=task_root,
        manifest_path=task_root / "task.json",
        registry_path="",
        content_digest=directory_digest(task_root),
    )
    world = Package(
        kind="world",
        package_id="example",
        version="1.0.0",
        release_id="1.0.0",
        ref="world://example@1.0.0",
        root=world_root,
        manifest_path=world_root / "package.json",
        registry_path="world/example/1.0.0",
        content_digest=directory_digest(world_root),
    )
    manifest = {
        "schema_id": "lifeworld.candidate-environment",
        "candidate_id": "candidate",
        "packages": [task.projection(tmp_path), world.projection(tmp_path)],
    }
    archive = _candidate_archive(task, {"task_id": "task"}, [task, world], manifest)
    with zipfile.ZipFile(__import__("io").BytesIO(archive)) as bundle:
        names = set(bundle.namelist())
    assert "task.json" in names
    assert CANDIDATE_PREFIX + "/candidate.json" in names
    assert CANDIDATE_PREFIX + "/registry/dataset/" in names
    assert CANDIDATE_PREFIX + "/registry/world/example/1.0.0/package.json" in names


def test_stage_task_uses_exact_candidate_builds(tmp_path: Path) -> None:
    task_root = tmp_path / "task"
    write_json(
        task_root / "task.json",
        {
            "software": [
                {
                    "kind": "app",
                    "package_id": "example-app",
                    "release_id": "old",
                    "version": "1.0.0",
                    "source_digest": "sha256:old",
                }
            ],
            "persona": {
                "ref": "persona://example@persona-example-v1.0.0",
                "content_digest": "old",
            },
            "geography": {
                "ref": "geography://example@1.0.0",
                "content_digest": "old",
            },
        },
    )
    task = Package(
        kind="task",
        package_id="task",
        version="1.0.0",
        release_id="task-v1.0.0",
        ref="task://task@task-v1.0.0",
        root=task_root,
        manifest_path=task_root / "task.json",
        registry_path="",
        content_digest=directory_digest(task_root),
    )
    manifest = {
        "packages": [
            {
                "kind": "app",
                "package_id": "example-app",
                "version": "1.0.0",
                "release_id": "example-app-v1.0.0",
                "ref": "app://example-app@1.0.0",
                "source_digest": "sha256:embedded",
            },
            {
                "ref": "persona://example@persona-example-v1.0.0",
                "source_digest": "sha256:persona",
            },
            {
                "ref": "geography://example@1.0.0",
                "source_digest": "sha256:geography",
            },
        ]
    }
    builds = {
        ("app", "example-app"): {
            "package_id": "example-app",
            "release_id": "example-app-v1.0.0-platform",
            "package_kind": "app",
            "package_version": "1.0.0",
            "source_tree_digest": "sha256:build",
        }
    }
    staged = _stage_task(task, manifest, builds)
    assert staged["software"][0]["release_id"] == "example-app-v1.0.0-platform"
    assert staged["software"][0]["source_digest"] == "sha256:build"
    assert staged["persona"]["content_digest"] == "persona"
    assert staged["geography"]["content_digest"] == "geography"


def test_stage_task_updates_every_candidate_persona_instance(tmp_path: Path) -> None:
    task_root = tmp_path / "task"
    principal_ref = "persona://principal@persona-principal-v1"
    staff_ref = "persona://staff@persona-staff-v1"
    principal = {
        "config": {
            "authority": {"subject_scope": ["principal"]},
            "facts": {},
            "scenario": {"context": {"required_sources": ["facts"]}},
        }
    }
    staff = {
        "actor_id": "staff",
        "persona": {"ref": staff_ref, "content_digest": "old"},
        "config": {
            "facts": {"desk": "service"},
            "scenario": {"context": {"required_sources": ["facts"]}},
        },
    }
    actors = {"principal": principal, "instances": [staff]}
    requirements = {
        "items": [
            {
                "id": "request",
                "values": {"document": "receipt"},
                "statement": "Find the {document}.",
                "owner": "principal",
                "known_by": ["principal"],
                "evidence": ["receipt"],
                "change_policy": None,
                "checks": [],
            }
        ],
        "evaluation_sha256": digest({"mode": "none"}),
        "actor_policy_sha256": actor_policy_digest(actors),
    }
    for role_id, role in (("principal", principal), ("staff", staff)):
        role["config"]["facts"]["requirements"] = projection(requirements, role_id)
    write_json(
        task_root / "task.json",
        {
            "persona": {"ref": principal_ref, "content_digest": "old"},
            "actors": actors,
            "instruction": "instruction.md",
            "verifier": {"mode": "none"},
            "requirements": requirements,
        },
    )
    (task_root / "instruction.md").write_text("Find the receipt.\n")
    task = Package(
        kind="task",
        package_id="task",
        version="1.0.0",
        release_id="task-v1.0.0",
        ref="task://task@task-v1.0.0",
        root=task_root,
        manifest_path=task_root / "task.json",
        registry_path="",
        content_digest=directory_digest(task_root),
    )
    manifest = {
        "packages": [
            {
                "kind": "persona",
                "package_id": "principal",
                "version": "1.0.0",
                "release_id": "persona-principal-v1",
                "ref": principal_ref,
                "source_digest": "sha256:principal",
            },
            {
                "kind": "persona",
                "package_id": "staff",
                "version": "1.0.0",
                "release_id": "persona-staff-v1",
                "ref": staff_ref,
                "source_digest": "sha256:staff",
            },
        ]
    }
    staged = _stage_task(
        task,
        manifest,
        {},
        {
            principal_ref: {
                "ref": "persona://principal@persona-principal-v1-platform",
                "release_id": "persona-principal-v1-platform",
                "package_id": "principal",
                "package_version": "1.0.0",
                "content_digest": "principal-upload",
            },
            staff_ref: {
                "ref": "persona://staff@persona-staff-v1-platform",
                "release_id": "persona-staff-v1-platform",
                "package_id": "staff",
                "package_version": "1.0.0",
                "content_digest": "staff-upload",
            },
        },
    )
    assert staged["persona"]["ref"] == (
        "persona://principal@persona-principal-v1-platform"
    )
    assert staged["persona"]["content_digest"] == "principal-upload"
    assert staged["actors"]["instances"][0]["persona"]["ref"] == (
        "persona://staff@persona-staff-v1-platform"
    )
    assert staged["actors"]["instances"][0]["persona"]["content_digest"] == (
        "staff-upload"
    )
    assert staged["requirements"]["actor_policy_sha256"] != (
        requirements["actor_policy_sha256"]
    )
    staff_facts = staged["actors"]["instances"][0]["config"]["facts"]
    assert staff_facts["desk"] == "service"
    assert staff_facts["requirements"]["items"] == []
    validate_bindings(
        staged["requirements"],
        text="Find the receipt.",
        evaluation={"mode": "none"},
        actors=staged["actors"],
    )


def test_human_approval_requires_every_quality_check() -> None:
    approval = {
        "schema_id": "lifeworld.human-environment-approval",
        "status": "approved",
        "reviewer": "reviewer",
        "summary": "Environment and trajectories were reviewed.",
        "checks": {
            "environment_realism": True,
            "task_quality": True,
            "access_contracts": True,
            "trajectory_review": True,
        },
    }
    _validate_approval(approval)
    approval["checks"]["task_quality"] = False
    with pytest.raises(WorkflowError, match="task_quality"):
        _validate_approval(approval)
