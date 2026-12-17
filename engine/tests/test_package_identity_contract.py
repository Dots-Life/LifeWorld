"""Machine IDs and stable software display text have separate contracts."""

import json

import pytest

from lifeworld.core.package_identity import valid_package_id
from lifeworld.plugins.manifest import load_manifest
from lifeworld.plugins.packaging import PackageBuildError
from lifeworld.plugins.scaffold import init_package
from lifeworld.plugins.submission import source_metadata


def test_software_keeps_ascii_ids_and_one_fixed_chinese_name(tmp_path):
    root = tmp_path / "source"
    init_package("sample-notes", root, command="notes", name="个人记事本", version="0.0")
    metadata = source_metadata(root)
    assert metadata["package_id"] == "sample-notes"
    assert metadata["release_id"] == "sample-notes-v0.0"
    assert metadata["display_name"] == "个人记事本"
    assert metadata["components"] == [{
        "kind": "app",
        "ref": "app://notes@0.0",
        "supported_interfaces": ["gui", "cli"],
        "gui_clients": [{"variant": "website", "kind": "website", "adapter": "renderer"}],
    }]
    manifest = json.loads((root / "worldengine.json").read_text())
    del manifest["display_name"]
    (root / "worldengine.json").write_text(json.dumps(manifest))
    with pytest.raises(PackageBuildError, match="display_name"):
        load_manifest(root)


@pytest.mark.parametrize("identifier", ["中文任务-v0.0", "bad/name", "dot..name", ".hidden", "contains space"])
def test_nonportable_machine_ids_fail_at_authoring(identifier):
    assert not valid_package_id(identifier)


def test_english_task_and_release_ids_remain_valid():
    assert valid_package_id("exam-bank-statement-translation-printing-v0.0")
    assert valid_package_id("example-neighborhub-v0.0")


@pytest.mark.parametrize("release_id", ["exam-paperdesk-sample-test", "candidate-draft", "sample-notes-v99"])
def test_release_label_does_not_impose_a_version_naming_convention(tmp_path, release_id):
    from lifeworld.task_package.run_spec import validate_run_spec

    root = tmp_path / "source"
    init_package("sample-notes", root, command="notes", name="个人记事本", version="0.0")
    path = root / "worldengine.json"
    manifest = json.loads(path.read_text())
    manifest["release_id"] = release_id
    path.write_text(json.dumps(manifest, ensure_ascii=False))
    metadata = source_metadata(root)
    task = {
        "execution": {"mode": "manual", "name": None},
        "software": [{"package_id": metadata["package_id"], "release_id": release_id,
                      "kind": metadata["kind"], "version": metadata["package_version"],
                      "source_digest": metadata["source_digest"]}],
    }
    assert validate_run_spec(task)["software"][0]["release_id"] == release_id
    assert load_manifest(root).version == "0.0"


def test_task_group_can_be_chinese_while_release_stays_portable():
    from lifeworld.task_package.identity import validate_task_identity

    value = {"task_id": "银行流水翻译与文印交付", "release_id": "bank-printing-first", "version": "0.0"}
    assert validate_task_identity(value) == value
    for field, invalid in [("task_id", "../任务"), ("task_id", "任务\u202e"), ("release_id", "中文版本"), ("version", "../0.0")]:
        with pytest.raises(ValueError):
            validate_task_identity({**value, field: invalid})
    for key in value:
        with pytest.raises(ValueError):
            validate_task_identity({k: v for k, v in value.items() if k != key})


def test_submission_notes_are_optional(tmp_path):
    root = tmp_path / "source"
    init_package("sample-notes", root, command="notes", name="个人记事本", version="0.0")
    (root / "SUBMISSION.md").unlink(missing_ok=True)
    assert source_metadata(root)["submission"] is None
    (root / "SUBMISSION.md").write_text(" \n")
    with pytest.raises(PackageBuildError, match="SUBMISSION.md"):
        source_metadata(root)
