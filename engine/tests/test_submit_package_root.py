"""submit_experiment_groups resolves tasks and dependencies from any packages/-shaped root.

Fixtures are self-contained: a small "shared" root with its own fresh catalog
stands in for packages/, so the tests do not depend on in-progress content
edits in the working tree.
"""

import hashlib
import importlib.util
from types import SimpleNamespace
import zipfile
import io
import json
import shutil
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "packages"
MAIL = ("app", "rlb04-mail", "1.0.0")
DRIVE = ("app", "rlb04-drive", "1.0.0")
PERSONA = "persona://zhou-ning-visa-1019@persona-zhou-ning-visa-1019-v1.0.0-native"
PERSONA_PATH = "persona/zhou-ning-visa-1019/persona-zhou-ning-visa-1019-v1.0.0-native"


def _submitter(shared):
    spec = importlib.util.spec_from_file_location(
        "submit_experiment_groups_under_test", ROOT / "harbor/scripts/submit_experiment_groups.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.PACKAGES = shared
    return module


def _copy(source_rel, target_root):
    shutil.copytree(SOURCE / source_rel, target_root / source_rel,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules"))


def _task(root, task_id, software):
    directory = root / "task" / task_id
    directory.mkdir(parents=True)
    (directory / "task.json").write_text(json.dumps({
        "schema_id": "lifeworld.task-package", "task_id": task_id, "version": "1.0.0",
        "release_id": task_id + "-r1",
        "software": [{"kind": k, "package_id": p, "version": v} for k, p, v in software],
        "persona": {"ref": PERSONA},
    }))


@pytest.fixture
def shared(tmp_path):
    """Stand-in for packages/: two Apps, one Persona, one task, fresh catalog."""
    root = tmp_path / "shared"
    for rel in ("app/rlb04-mail/1.0.0", "app/rlb04-drive/1.0.0", PERSONA_PATH):
        _copy(rel, root)
    _task(root, "shared-task", [MAIL, DRIVE])
    sys.path[:0] = [str(ROOT), str(ROOT / "harbor/scripts")]
    import content_workflow as wf
    catalog = {"software": {}, "personas": {}}
    for rel in ("app/rlb04-mail/1.0.0", "app/rlb04-drive/1.0.0"):
        package = wf._load_package(root / rel / "worldengine.json")
        catalog["software"][package.ref] = {"path": rel, "source_digest": "sha256:" + package.content_digest.removeprefix("sha256:")}
    persona = wf._load_package(root / PERSONA_PATH / "package.json")
    catalog["personas"][PERSONA] = {"path": PERSONA_PATH, "source_digest": persona.content_digest}
    # The resolver now follows the Persona's declared desktop-data dependency.
    desktop = root / "desktop-data/cn-personal-desktop/2026-08"
    desktop.mkdir(parents=True)
    (desktop / "manifest.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.desktop-data-pack",
                "pack_id": "cn-personal-desktop",
                "version": "2026-08",
            }
        )
    )
    (root / "catalog.json").write_text(json.dumps(catalog))
    return root


def _colleague(tmp_path, *, with_app=True, extra_software=()):
    """A colleague's directory: own task + collection, maybe one own App, no catalog."""
    root = tmp_path / "colleague-packages"
    _task(root, "colleague-task", [MAIL, DRIVE, *extra_software])
    (root / "collections").mkdir()
    (root / "collections/mine.json").write_text(json.dumps({"package_roots": ["task/colleague-task"]}))
    if with_app:
        _copy("app/rlb04-mail/1.0.0", root)
    return root


def _options(module, tmp_path, **config):
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps({"name_prefix": "unit", "models": ["m"], "harnesses": ["h"], **config}))
    return module.load_options(["--config", str(path)])


def test_default_root_is_the_maintained_packages(tmp_path, shared):
    module = _submitter(shared)
    options = _options(module, tmp_path, task_ids=["shared-task"])
    assert options["package_root"] == shared.resolve()
    software, personas = module.resolve_dependencies(module.resolve_tasks(options), options["package_root"])
    assert {(p.kind, p.package_id, p.version) for p in software} == {MAIL, DRIVE}
    assert all(p.root.is_relative_to(shared) for p in [*software, *personas])


def test_candidate_data_is_derived_from_persona_dependencies_without_a_manual_list(
    tmp_path, shared
):
    module = _submitter(shared)
    options = _options(module, tmp_path, task_ids=["shared-task"])
    tasks = module.resolve_tasks(options)
    data = module.candidate_data_packages(options, ["shared-task"], tasks=tasks)
    assert [p.ref for p in data["shared-task"]] == [
        "desktop-data://cn-personal-desktop@2026-08"
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        module.write_candidate_data(archive, tasks[0], data["shared-task"])
    with zipfile.ZipFile(io.BytesIO(buffer.getvalue())) as archive:
        assert (
            ".lifeworld-candidate/registry/desktop-data/cn-personal-desktop/2026-08/manifest.json"
            in archive.namelist()
        )


def test_outside_root_uses_own_packages_then_shared_ones(tmp_path, shared):
    module = _submitter(shared)
    root = _colleague(tmp_path)
    options = _options(module, tmp_path, collection="mine", package_root=str(root))
    tasks = module.resolve_tasks(options)
    assert tasks[0].root == (root / "task/colleague-task").resolve()
    software, personas = module.resolve_dependencies(tasks, options["package_root"])
    roots = {(p.kind, p.package_id, p.version): p.root for p in software}
    assert roots[MAIL].is_relative_to(root.resolve())       # own copy (identical bytes)
    assert roots[DRIVE].is_relative_to(shared.resolve())    # shared App
    assert personas[0].root.is_relative_to(shared.resolve())
    # Each package projects against its own root.
    for package in [*software, *personas]:
        assert package.projection(package.root.parents[2])["source_path"].count("/") == 2


def test_task_upload_pins_indirect_software_from_its_resolved_closure(tmp_path, shared):
    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    path = task.root / "task.json"
    value = json.loads(path.read_text())
    value["software"] = value["software"][:1]
    path.write_text(json.dumps(value))
    builds = {
        key: {
            "package_kind": key[0],
            "package_id": key[1],
            "package_version": key[2],
            "release_id": key[1] + "-r1",
            "source_tree_digest": "sha256:" + "a" * 64,
        }
        for key in (MAIL, DRIVE, ("app", "unrelated", "1"))
    }
    manifest = {
        "packages": [],
        "task_software": {
            task.package_id: [
                {"kind": key[0], "package_id": key[1], "version": key[2]}
                for key in (MAIL, DRIVE)
            ]
        },
    }
    uploaded = []

    class Platform:
        def call(self, path, body, **kwargs):
            assert path == "/api/development/tasks"
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                uploaded.append(json.loads(archive.read("task.json")))
            return {"id": "upload"}

    receipt = SimpleNamespace(
        value={"tasks": {}}, save=lambda: None, lock=threading.RLock()
    )
    module.assemble_task(
        Platform(),
        receipt,
        task,
        manifest,
        builds,
        {},
        {},
        "fixture",
        queue_build=False,
    )
    assert uploaded[0]["software"] == [
        module.wf._selection(builds[key]) for key in (MAIL, DRIVE)
    ]
    assert json.loads(path.read_text())["software"] == value["software"]


def test_task_software_projection_keeps_explicit_override_only(tmp_path, shared):
    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    path = task.root / "task.json"
    value = json.loads(path.read_text())
    value["software"] = [
        {"kind": "app", "package_id": "rlb04-mail", "version": "1.0.0"},
        {"kind": "app", "package_id": "rlb04-mail", "version": "1.0.0"},
    ]
    path.write_text(json.dumps(value))
    assert module.task_software_selections(task) == [
        {"kind": "app", "package_id": "rlb04-mail", "version": "1.0.0"}
    ]


def test_task_software_projection_rejects_conflicting_versions(tmp_path, shared):
    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    path = task.root / "task.json"
    value = json.loads(path.read_text())
    value["software"] = [
        {"kind": "app", "package_id": "rlb04-mail", "version": "1.0.0"},
        {"kind": "app", "package_id": "rlb04-mail", "version": "2.0.0"},
    ]
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="同时选择了"):
        module.task_software_selections(task)


def test_task_closure_adds_missing_dependency_without_replacing_explicit_pin(tmp_path, shared):
    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    path = task.root / "task.json"
    value = json.loads(path.read_text())
    value["software"] = [{"kind": MAIL[0], "package_id": MAIL[1], "version": MAIL[2]}]
    path.write_text(json.dumps(value))
    registry = SimpleNamespace(collect=lambda docs: [
        SimpleNamespace(kind=key[0], documents=({"schema_id": "lifeworld.python-package", "package_id": key[1], "version": key[2]},))
        for key in [(*MAIL[:2], "old-template"), MAIL, DRIVE]
    ])
    assert module.task_software_selections(task, registry=registry) == [
        {"kind": key[0], "package_id": key[1], "version": key[2]} for key in (MAIL, DRIVE)
    ]


def test_same_identity_with_different_bytes_is_rejected(tmp_path, shared):
    module = _submitter(shared)
    root = _colleague(tmp_path)
    manifest = root / "app/rlb04-mail/1.0.0/worldengine.json"
    manifest.write_text(manifest.read_text() + "\n")
    options = _options(module, tmp_path, collection="mine", package_root=str(root))
    with pytest.raises(ValueError, match="内容不同"):
        module.resolve_dependencies(module.resolve_tasks(options), options["package_root"])


def test_missing_dependency_is_named(tmp_path, shared):
    module = _submitter(shared)
    root = _colleague(tmp_path, with_app=False, extra_software=[("app", "only-in-dreams", "9.9.9")])
    options = _options(module, tmp_path, collection="mine", package_root=str(root))
    with pytest.raises(ValueError, match="only-in-dreams"):
        module.resolve_dependencies(module.resolve_tasks(options), options["package_root"])


def test_stale_shared_catalog_digest_is_reported_only_when_used(tmp_path, shared):
    module = _submitter(shared)
    catalog = json.loads((shared / "catalog.json").read_text())
    catalog["software"]["app://rlb04drive@1.0.0"]["source_digest"] = "sha256:" + "0" * 64
    catalog["software"]["app://gone@1.0.0"] = {"path": "app/gone/1.0.0", "source_digest": "sha256:" + "0" * 64}
    (shared / "catalog.json").write_text(json.dumps(catalog))
    root = _colleague(tmp_path)
    options = _options(module, tmp_path, collection="mine", package_root=str(root))
    with pytest.raises(ValueError, match="catalog 摘要已过期.*rlb04-drive"):
        module.resolve_dependencies(module.resolve_tasks(options), options["package_root"])
    # A colleague who ships their own copy of that App is not blocked by it.
    _copy("app/rlb04-drive/1.0.0", root)
    software, _ = module.resolve_dependencies(module.resolve_tasks(options), options["package_root"])
    assert all(p.root.is_relative_to(root.resolve()) for p in software)


def test_relative_root_follows_the_config_and_build_ids_stay_platform_only(tmp_path, shared):
    module = _submitter(shared)
    _colleague(tmp_path)
    options = _options(module, tmp_path, collection="mine", package_root="colleague-packages")
    assert options["package_root"] == (tmp_path / "colleague-packages").resolve()
    with pytest.raises(ValueError, match="task_build_ids"):
        _options(module, tmp_path, task_build_ids=["b"], package_root=str(tmp_path))


def test_persona_reuses_standard_publication_and_otherwise_uploads(tmp_path, shared):
    module = _submitter(shared)
    import content_workflow as wf
    (shared / PERSONA_PATH / "SUBMISSION.md").unlink()
    persona = wf._load_package(shared / PERSONA_PATH / "package.json")
    standard = {"author": "standard", "ref": persona.ref, "version": persona.version,
                "content_digest": persona.content_digest.removeprefix("sha256:"), "state": "validated"}

    class Platform:
        calls = []

        def call(self, path, body=None, **kwargs):
            self.calls.append(path)
            assert path == "/api/development/personas"
            if body is None:
                return {"personas": [{**standard, "author": "someone"}, standard]}
            # A new release without notes is uploaded as it is.
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                assert "SUBMISSION.md" not in archive.namelist()
            return {**standard, "author": "unit", "state": "validated"}

    client = Platform()
    row = module.publish_persona(client, None, persona, {}, "prefix")
    assert row["author"] == "standard" and row["package_version"] == persona.version
    module.publish_persona(client, None, persona, {}, "prefix")
    assert client.calls == ["/api/development/personas"]
    client._standard_personas = []
    receipt = SimpleNamespace(value={"personas": {}}, save=lambda: None, lock=threading.RLock())
    row = module.publish_persona(client, receipt, persona, {}, "prefix")
    assert row["author"] == "unit" and receipt.value["personas"][persona.ref]["upload"]["author"] == "unit"


def test_pre_submit_check_runs_the_delivery_verifier_before_upload(tmp_path, shared):
    module = _submitter(shared)
    marker = tmp_path / "checked"
    ok = {"pre_submit_check": ["{python}", "-c", f"open({str(marker)!r},'w').write(__import__('sys').argv[1])", "{config_dir}"]}
    options = _options(module, tmp_path, task_ids=["shared-task"], **ok)
    module.run_pre_submit_check(options)
    assert marker.read_text() == str(tmp_path)
    module.run_pre_submit_check(_options(module, tmp_path, task_ids=["shared-task"]))  # optional
    bad = _options(module, tmp_path, task_ids=["shared-task"], pre_submit_check=["{python}", "-c", "raise SystemExit(3)"])
    with pytest.raises(RuntimeError, match="退出码 3"):
        module.run_pre_submit_check(bad)
    with pytest.raises(ValueError, match="argv"):
        module.run_pre_submit_check(_options(module, tmp_path, task_ids=["shared-task"], pre_submit_check="verify.sh"))


CARRIED = Path(__file__).parent / "fixtures" / "carried_desktop_persona"
CARRIED_PERSONA = "persona/chen-mo/chen-mo-rnext02-four-d6ac4ba055fede6b"
CARRIED_PACK = "desktop-data/cn-personal-desktop/2026.11.81035"


def _carried_root(tmp_path):
    """A submission directory holding a Persona and the exact desktop pack it uses."""
    root = tmp_path / "submitted"
    shutil.copytree(CARRIED / "persona" / Path(CARRIED_PERSONA).name, root / CARRIED_PERSONA)
    shutil.copytree(CARRIED / CARRIED_PACK, root / CARRIED_PACK)
    return root


def test_persona_upload_carries_its_exact_desktop_pack(tmp_path, shared):
    module = _submitter(shared)
    import content_workflow as wf
    root = _carried_root(tmp_path)
    persona = wf._load_package(root / CARRIED_PERSONA / "package.json")
    sent = []

    class Platform:
        _standard_personas = []

        def call(self, path, body=None, **kwargs):
            sent.append(body)
            return {"state": "validated", "version": persona.version}

    receipt = SimpleNamespace(value={"personas": {}}, save=lambda: None, lock=threading.RLock())
    module.publish_persona(Platform(), receipt, persona, {}, "prefix")
    with zipfile.ZipFile(io.BytesIO(sent[0])) as archive:
        names = set(archive.namelist())
    carried = {n for n in names if n.startswith(module.DEPENDENCY_DIRECTORY + "/")}
    expected = {f"{module.DEPENDENCY_DIRECTORY}/{CARRIED_PACK}/{p.relative_to(root / CARRIED_PACK).as_posix()}"
                for p in (root / CARRIED_PACK).rglob("*") if p.is_file()}
    assert carried == expected
    assert "package.json" in names
    # The receipt keys on the Persona bytes alone: earlier receipts stay valid.
    plain = hashlib.sha256(module.build_archive(persona, {})).hexdigest()
    assert receipt.value["personas"][persona.ref]["archive_sha256"] == plain


def test_persona_without_a_local_desktop_pack_is_uploaded_as_is(tmp_path, shared):
    """The platform may already publish the pack; its exact-digest check decides."""
    module = _submitter(shared)
    import content_workflow as wf
    root = _carried_root(tmp_path)
    shutil.rmtree(root / CARRIED_PACK)
    persona = wf._load_package(root / CARRIED_PERSONA / "package.json")
    assert module.persona_archive(persona, {}) == module.build_archive(persona, {})


def test_task_uploads_run_concurrently_and_keep_task_order(tmp_path, shared, monkeypatch):
    module = _submitter(shared)
    in_flight = threading.Barrier(3, timeout=10)   # all three uploads at once
    finished = []

    def assemble(client, receipt, task, manifest, builds, uploads, overlays, prefix, data=()):
        in_flight.wait()
        finished.append(task.package_id)
        return {"build": {"id": "build-" + task.package_id}, "data": data}

    monkeypatch.setattr(module, "assemble_task", assemble)
    tasks = [SimpleNamespace(package_id=f"t{i}") for i in range(3)]
    rows = module.assemble_tasks(None, None, tasks, {}, {}, {}, {}, "p", {"t1": ("d",)}, workers=3)
    assert [r["build"]["id"] for r in rows] == ["build-t0", "build-t1", "build-t2"]
    assert rows[1]["data"] == ("d",) and sorted(finished) == ["t0", "t1", "t2"]


def test_persona_uploads_run_concurrently(tmp_path, shared, monkeypatch):
    module = _submitter(shared)
    in_flight = threading.Barrier(2, timeout=10)

    def publish(client, receipt, package, overlays, prefix):
        in_flight.wait()
        return {"ref": package.ref}

    monkeypatch.setattr(module, "publish_persona", publish)
    personas = [SimpleNamespace(ref="persona://a@1"), SimpleNamespace(ref="persona://b@1")]
    uploads = module.publish_personas(None, None, personas, {}, "p", workers=2)
    assert uploads == {"persona://a@1": {"ref": "persona://a@1"}, "persona://b@1": {"ref": "persona://b@1"}}


def test_resumed_software_checks_identity_without_rewriting_unchanged_receipt(tmp_path, shared, monkeypatch):
    module = _submitter(shared)
    import content_workflow as wf
    package = wf._load_package(shared / "app/rlb04-mail/1.0.0/worldengine.json")
    digest = hashlib.sha256(module.build_archive(package, {})).hexdigest()
    build = {"id": "b1", "state": "compiled", "original_source_digest": digest}
    receipt = module.Receipt(tmp_path / "receipt.json", {})
    receipt.value["software"]["app/rlb04-mail@1.0.0"] = {"archive_sha256": digest, "build": build}
    receipt.save()
    saved = []
    monkeypatch.setattr(receipt, "save", lambda: saved.append(True))
    polled = []
    def poll(client, path, timeout):
        polled.append(path)
        return dict(build)
    monkeypatch.setattr(module, "wait_compiled", poll)
    module.publish_software(None, receipt, package, {}, "p", 10)
    assert polled == ["/api/development/builds/b1"]
    assert saved == []
    build["original_source_digest"] = "wrong"
    with pytest.raises(RuntimeError, match="源码与本地不一致"):
        module.publish_software(None, receipt, package, {}, "p", 10)
    assert saved == []


def test_task_build_receipt_is_saved_only_when_platform_state_changes(tmp_path, shared, monkeypatch):
    module = _submitter(shared)
    saved = []
    receipt = SimpleNamespace(lock=threading.RLock(), save=lambda: saved.append(True))
    row = {"build": {"id": "b1", "state": "building"}}
    monkeypatch.setattr(module, "wait_compiled", lambda *a: {"id": "b1", "state": "compiled"})
    assert module.wait_task_build(None, receipt, row, 10)["state"] == "compiled"
    assert saved == [True]
    assert module.wait_task_build(None, receipt, row, 10)["state"] == "compiled"
    assert saved == [True]


class _Platform:
    """In-memory experiment API: create a group, append Tasks idempotently."""

    def __init__(self):
        self.groups, self.calls = {}, []
        self.lock = threading.Lock()

    def _trials(self, task_ids, harnesses):
        return [{"package_id": t, "agent_name": h, "attempt_index": 1}
                for t in task_ids for h in harnesses]

    def send(self, method, path, data, headers, timeout):
        body = json.loads(data)
        with self.lock:
            self.calls.append((path, sorted(b.removeprefix("b-") for b in body["task_build_ids"])))
            if path == "/api/experiments":
                tasks = [b.removeprefix("b-") for b in body["task_build_ids"]]
                group = self.groups.setdefault("g1", {
                    "id": "g1", "name": body["name"], "harnesses": body["harnesses"],
                    "tasks": tasks, "appended_task_build_ids": []})
            else:
                group = self.groups[path.split("/")[3]]
                for build in body["task_build_ids"]:
                    task = build.removeprefix("b-")
                    if task not in group["tasks"]:
                        group["tasks"].append(task)
                        group["appended_task_build_ids"].append(build)
            return {**group, "trials": self._trials(group["tasks"], group["harnesses"])}

    def call(self, path, body=None, **kwargs):
        group = self.groups[path.rsplit("/", 1)[1]]
        return {**group, "trials": self._trials(group["tasks"], group["harnesses"])}


def _pipeline_options(module):
    return {"name_prefix": "exp", "models": ["m"], "harnesses": ["h1", "h2"], "concurrency": 330,
            "infrastructure_retry": {}, **{k: None for k in module.SELECTION_FIELDS}}


def _receipt():
    return SimpleNamespace(value={"groups": {}}, save=lambda: None, lock=threading.RLock())


def _run(module, platform, receipt, ids, *, slots=2, fail_upload=(), fail_build=(), hold=None):
    pipeline = module.ExperimentPipeline(platform, receipt, _pipeline_options(module), sleep=lambda s: None)

    def assemble(task):
        if task.package_id in fail_upload:
            raise RuntimeError("HTTP 400 upload")
        return {"build": {"id": "b-" + task.package_id}}

    def wait(task, row):
        if task.package_id in fail_build:
            raise RuntimeError("Harbor 应用域名校验失败")
        if hold and task.package_id in hold:
            assert hold[task.package_id].wait(10)
        return {"id": row["build"]["id"]}

    tasks = [SimpleNamespace(package_id=t) for t in ids]
    return module.run_assembly_slots(tasks, assemble, wait, pipeline.join, slots=slots, receipt=receipt)


def test_compiled_tasks_join_one_group_and_failures_free_their_slot(tmp_path, shared):
    module = _submitter(shared)
    platform, receipt = _Platform(), _receipt()
    ids = ["a", "bad-host", "b", "upload-fails", "c", "d"]
    failures = _run(module, platform, receipt, ids, fail_upload={"upload-fails"}, fail_build={"bad-host"})
    assert set(failures) == {"bad-host", "upload-fails"}
    assert "域名" in failures["bad-host"] and receipt.value["failed_tasks"] == failures
    assert sorted(platform.groups["g1"]["tasks"]) == ["a", "b", "c", "d"]
    assert sum(path == "/api/experiments" for path, _ in platform.calls) == 1
    assert sorted(receipt.value["groups"]["m"]["task_ids"]) == ["a", "b", "c", "d"]


def test_lanes_keep_compiling_while_an_admission_is_in_flight(tmp_path, shared):
    """Compiled Tasks queue for the joiner; the next admission takes them all."""
    module = _submitter(shared)
    platform, receipt = _Platform(), _receipt()
    gate, entered = threading.Event(), threading.Event()
    send = platform.send

    def slow_send(method, path, data, headers, timeout):
        if path == "/api/experiments":
            entered.set()
            assert gate.wait(10)                    # first admission in flight
        return send(method, path, data, headers, timeout)

    platform.send = slow_send
    release = {t: threading.Event() for t in "bcde"}
    worker = threading.Thread(target=lambda: _run(module, platform, receipt, list("abcde"),
                                                  slots=1, hold=release))
    worker.start()
    assert entered.wait(10)                         # "a" is being admitted
    for t in "bcde":                                # one lane compiles the rest meanwhile
        release[t].set()
    import time as _time
    _time.sleep(0.5)
    gate.set()
    worker.join(10)
    assert [tasks for _, tasks in platform.calls] == [["a"], ["b", "c", "d", "e"]]


def test_rerun_resumes_the_same_group_without_duplicate_trials(tmp_path, shared):
    module = _submitter(shared)
    platform, receipt = _Platform(), _receipt()
    _run(module, platform, receipt, ["a", "b", "bad"], fail_build={"bad"}, slots=3)
    calls = len(platform.calls)
    assert list(_run(module, platform, receipt, ["a", "b", "bad"], fail_build={"bad"}, slots=3)) == ["bad"]
    assert len(platform.calls) == calls             # joined Tasks are not re-sent
    assert sorted(platform.groups["g1"]["tasks"]) == ["a", "b"]


def test_append_that_lands_before_the_receipt_is_not_duplicated(tmp_path, shared):
    """Crash between the platform append and the receipt save, then rerun."""
    module = _submitter(shared)
    platform, receipt = _Platform(), _receipt()
    pipeline = module.ExperimentPipeline(platform, receipt, _pipeline_options(module))
    pipeline.join({"a": "b-a"})
    pipeline.join({"b": "b-b"})
    receipt.value["groups"]["m"]["task_ids"].remove("b")  # receipt lost the append
    pipeline.join({"b": "b-b"})
    assert platform.groups["g1"]["tasks"] == ["a", "b"]
    assert receipt.value["groups"]["m"]["task_ids"] == ["a", "b"]


def test_transient_platform_error_is_retried_not_charged_to_the_task(tmp_path, shared):
    module = _submitter(shared)
    platform, receipt = _Platform(), _receipt()
    slept = []
    pipeline = module.ExperimentPipeline(platform, receipt, _pipeline_options(module), sleep=slept.append)
    send, failures = platform.send, [2]

    def flaky(method, path, data, headers, timeout):
        if failures[0]:
            failures[0] -= 1
            raise RuntimeError(f"平台 API {path} 返回 HTTP 500: Internal Server Error")
        return send(method, path, data, headers, timeout)

    platform.send = flaky
    pipeline.join({"a": "b-a"})
    assert slept == [30, 60] and platform.groups["g1"]["tasks"] == ["a"]


def test_client_errors_are_not_retried(tmp_path, shared):
    module = _submitter(shared)
    platform, receipt = _Platform(), _receipt()
    pipeline = module.ExperimentPipeline(platform, receipt, _pipeline_options(module), sleep=lambda s: None)
    platform.send = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("HTTP 409: 实验已停止"))
    with pytest.raises(RuntimeError, match="409"):
        pipeline.join({"a": "b-a"})


def test_build_interrupted_by_restart_is_requeued_but_content_errors_are_not(tmp_path, shared):
    module = _submitter(shared)
    states = {"b-1": "failed", "b-2": "compiled", "b-bad": "failed"}
    errors = {"b-1": "平台重启中断了本次构建，请重新装配。", "b-bad": "engine_gui_hosts contains an invalid application host"}
    queued = []

    class Client:
        def call(self, path, body=None, **kwargs):
            if path.endswith("/runs"):
                queued.append(path)
                return {"id": "b-2", "state": "queued"}
            build = path.rsplit("/", 1)[1]
            return {"id": build, "state": states[build], "error": errors.get(build)}

    receipt = SimpleNamespace(value={}, save=lambda: None, lock=threading.RLock())
    row = {"upload": {"id": "u-1"}, "build": {"id": "b-1"}}
    assert module.wait_task_build(Client(), receipt, row, 30)["id"] == "b-2"
    assert queued == ["/api/development/tasks/u-1/runs"] and row["build"]["id"] == "b-2"
    bad = {"upload": {"id": "u-2"}, "build": {"id": "b-bad"}}
    with pytest.raises(RuntimeError, match="invalid application host"):
        module.wait_task_build(Client(), receipt, bad, 30)
    assert queued == ["/api/development/tasks/u-1/runs"]


def test_status_poll_timeout_keeps_waiting_instead_of_failing_the_task(tmp_path, shared):
    module = _submitter(shared)
    answers = [TimeoutError("timed out"), OSError("reset"), {"id": "b", "state": "building"},
               {"id": "b", "state": "compiled"}]

    class Client:
        def call(self, path, body=None, **kwargs):
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

    assert module.wait_compiled(Client(), "/x", 600, sleep=lambda s: None)["state"] == "compiled"
    assert answers == []


def test_persona_carriage_rejection_does_not_silently_drop_dependencies(
    tmp_path, shared
):
    """An incompatible Engine must reject the current input without downgrading."""
    module = _submitter(shared)
    import content_workflow as wf
    root = _carried_root(tmp_path)
    persona = wf._load_package(root / CARRIED_PERSONA / "package.json")
    sent = []

    class Platform:
        _standard_personas = []

        def call(self, path, body=None, **kwargs):
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                carried = any(n.startswith(module.DEPENDENCY_DIRECTORY) for n in archive.namelist())
            sent.append(carried)
            if carried:
                raise RuntimeError("平台 API /api/development/personas 返回 HTTP 400: "
                                   "人物包校验失败：Persona identity differs when its dependencies are carried")
            return {"state": "validated", "version": persona.version}

    receipt = SimpleNamespace(value={"personas": {}}, save=lambda: None, lock=threading.RLock())
    with pytest.raises(RuntimeError, match="identity differs"):
        module.publish_persona(Platform(), receipt, persona, {}, "p")
    assert sent == [True]
    assert receipt.value["personas"] == {}


def _embedded_roles(task, name="embedded-roles", dependencies=()):
    from lifeworld.core.events import ENGINE_VERSION

    root = task.root / "content" / "organization" / name / "1.0.0"
    root.mkdir(parents=True)
    (root / "world-overlay.json").write_text("{}")
    (root / "package.json").write_text(json.dumps({
        "schema_id": "lifeworld.organization-package", "engine_version": ENGINE_VERSION,
        "package_id": name, "version": "1.0.0", "world_overlay": "world-overlay.json",
        "actor_roles": [], "app_dependencies": list(dependencies), "organization_dependencies": [],
    }))
    path = task.root / "task.json"
    value = json.loads(path.read_text())
    value.setdefault("organizations", []).append({"ref": f"organization://{name}@1.0.0"})
    path.write_text(json.dumps(value))
    return root


def test_embedded_roles_keep_transitive_software_and_task_archive(tmp_path, shared):
    from lifeworld.plugins.dependency_closure import PackageClosure

    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    path = task.root / "task.json"
    value = json.loads(path.read_text())
    value["software"] = value["software"][:1]
    path.write_text(json.dumps(value))
    roles = _embedded_roles(task, dependencies=["app://rlb04-drive@1.0.0"])
    software, _ = module.resolve_dependencies([task], shared)
    assert {(p.kind, p.package_id, p.version) for p in software} == {MAIL, DRIVE}
    registry = PackageClosure([shared])
    assert {tuple(row[k] for k in ("kind", "package_id", "version"))
            for row in module.task_software_selections(task, registry=registry)} == {MAIL, DRIVE}
    data = module.candidate_data_packages({"package_root": shared}, [task.package_id], tasks=[task], registry=registry)
    assert len(data[task.package_id]) == 1
    with zipfile.ZipFile(io.BytesIO(module.wf.package_archive(task))) as archive:
        assert archive.read("content/organization/embedded-roles/1.0.0/package.json") == (roles / "package.json").read_bytes()


def test_embedded_roles_still_reject_missing_transitive_dependency(tmp_path, shared):
    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    _embedded_roles(task, dependencies=["app://missing-application@1.0.0"])
    with pytest.raises(ValueError, match="Missing package dependency"):
        module.resolve_dependencies([task], shared)


@pytest.mark.parametrize("invalid", ["identity", "authority", "escape"])
def test_embedded_roles_retain_identity_authority_and_path_validation(tmp_path, shared, invalid):
    module = _submitter(shared)
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["shared-task"]))[0]
    roles = _embedded_roles(task)
    marker = roles / "package.json"
    value = json.loads(marker.read_text())
    if invalid == "identity":
        value["package_id"] = "wrong-package"
    elif invalid == "authority":
        value["actor_roles"] = [{"role_id": "owner", "authority": "not-an-authority-object"}]
    else:
        outside = tmp_path / "external-roles"
        roles.rename(outside)
        roles.symlink_to(outside, target_is_directory=True)
    if invalid != "escape":
        marker.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        module.resolve_dependencies([task], shared)


def test_embedded_role_identity_is_scoped_to_its_own_task(tmp_path, shared):
    from lifeworld.plugins.dependency_closure import PackageClosure

    module = _submitter(shared)
    _task(shared, "first", [])
    _task(shared, "second", [])
    tasks = module.resolve_tasks(_options(module, tmp_path, task_ids=["first", "second"]))
    _embedded_roles(tasks[0], dependencies=["app://rlb04-mail@1.0.0"])
    _embedded_roles(tasks[1], dependencies=["app://rlb04-drive@1.0.0"])
    registry = PackageClosure([shared])
    for task, expected in zip(tasks, [MAIL, DRIVE], strict=True):
        assert module.task_software_selections(task, registry=registry) == [
            dict(zip(("kind", "package_id", "version"), expected, strict=True))
        ]


def test_embedded_roles_follow_nested_static_roles_before_external_software(tmp_path, shared):
    from lifeworld.plugins.dependency_closure import PackageClosure

    module = _submitter(shared)
    _task(shared, "nested", [])
    task = module.resolve_tasks(_options(module, tmp_path, task_ids=["nested"]))[0]
    outer = _embedded_roles(task, "outer")
    _embedded_roles(task, "inner", dependencies=["app://rlb04-drive@1.0.0"])
    marker = outer / "package.json"
    value = json.loads(marker.read_text())
    value["organization_dependencies"] = ["organization://inner@1.0.0"]
    marker.write_text(json.dumps(value))
    marker = task.root / "task.json"
    value = json.loads(marker.read_text())
    value["organizations"] = [{"ref": "organization://outer@1.0.0"}]
    marker.write_text(json.dumps(value))
    assert module.task_software_selections(task, registry=PackageClosure([shared])) == [
        {"kind": "app", "package_id": "rlb04-drive", "version": "1.0.0"}
    ]
