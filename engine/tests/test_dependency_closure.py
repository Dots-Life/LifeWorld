"""Submission follows indirect package refs and carries only the needed data."""

import hashlib
import json

import pytest

from lifeworld.plugins.dependency_closure import PackageClosure
from worldengine_sdk.file_inventory import file_inventory


def write(root, relative, value):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path


def test_transitive_data_and_software_component_aliases_are_resolved(tmp_path):
    write(
        tmp_path,
        "world/town/1/package.json",
        {
            "version": "1",
            "base_packs": [{"ref": "world-data://base@1"}],
            "organization_dependencies": ["organization://desk@1"],
        },
    )
    write(
        tmp_path,
        "world-data/base/1/manifest.json",
        {"version": "1", "dependencies": ["geography://map@2"]},
    )
    write(tmp_path, "geography/map/2/package.json", {"version": "2"})
    write(
        tmp_path,
        "organization/desk-package/1/worldengine.json",
        {
            "kind": "organization",
            "package_id": "desk-package",
            "version": "1",
            "organization": "organization.json",
        },
    )
    write(
        tmp_path,
        "organization/desk-package/1/organization.json",
        {"package_id": "desk", "app_dependencies": ["app://api@1"]},
    )
    write(
        tmp_path,
        "app/backend-package/1/worldengine.json",
        {
            "kind": "app",
            "package_id": "backend-package",
            "version": "1",
            "app": "app.json",
        },
    )
    write(tmp_path, "app/backend-package/1/app.json", {"app_id": "api"})
    result = PackageClosure([tmp_path]).collect([{"world": {"ref": "world://town@1"}}])
    assert {p.relative for p in result} == {
        "world/town/1",
        "world-data/base/1",
        "geography/map/2",
        "organization/desk-package/1",
        "app/backend-package/1",
    }


def test_excluded_world_defaults_are_not_required_or_carried(tmp_path):
    write(
        tmp_path,
        "world/town/1/package.json",
        {
            "version": "1",
            "organization_dependencies": ["organization://not-installed@1"],
        },
    )
    task = {
        "world": {"ref": "world://town@1"},
        "organization_selection": {"exclude_refs": ["organization://not-installed@1"]},
    }
    assert [p.relative for p in PackageClosure([tmp_path]).collect([task])] == [
        "world/town/1"
    ]


def test_missing_indirect_dependency_is_named_and_cycles_do_not_expand_forever(
    tmp_path,
):
    source = write(
        tmp_path,
        "world-data/base/1/manifest.json",
        {"version": "1", "dependencies": ["geography://missing@1"]},
    )
    with pytest.raises(ValueError, match="geography://missing@1"):
        PackageClosure([tmp_path]).collect(["world-data://base@1"])
    source.write_text(
        json.dumps({"version": "1", "dependencies": ["world-data://base@1"]})
    )
    assert len(PackageClosure([tmp_path]).collect(["world-data://base@1"])) == 1


def test_component_and_versioned_dataset_keep_their_current_registry_layout(tmp_path):
    write(
        tmp_path,
        "component/payments/2/worldengine.json",
        {
            "kind": "component",
            "package_id": "payments",
            "version": "2",
            "dependencies": ["dataset://transactions@rev1"],
        },
    )
    write(
        tmp_path,
        "dataset/source/transactions/rev1/dataset.json",
        {
            "dataset_id": "transactions",
            "revision": "rev1",
        },
    )
    assert {
        p.relative
        for p in PackageClosure([tmp_path]).collect(["component://payments@2"])
    } == {
        "component/payments/2",
        "dataset/source/transactions/rev1",
    }


def test_bundle_can_supply_an_app_component_alias(tmp_path):
    write(
        tmp_path,
        "bundle/office-suite/1/worldengine.json",
        {
            "kind": "bundle",
            "package_id": "office-suite",
            "version": "1",
            "app": "app.json",
        },
    )
    write(tmp_path, "bundle/office-suite/1/app.json", {"app_id": "office"})
    assert [
        p.relative for p in PackageClosure([tmp_path]).collect(["app://office@1"])
    ] == ["bundle/office-suite/1"]


def test_uri_text_in_story_facts_is_not_a_package_dependency(tmp_path):
    assert (
        PackageClosure([tmp_path]).collect(
            [
                {
                    "facts": {
                        "quoted_text": "app://not-installed@1",
                        "examples": ["world://not-installed@1"],
                    },
                }
            ]
        )
        == []
    )


def test_inventory_preserves_content_modes_empty_directories_and_manifest_exclusion(
    tmp_path,
):
    (tmp_path / "empty").mkdir()
    file = tmp_path / "run"
    file.write_bytes(b"program\x00")
    file.chmod(0o755)
    (tmp_path / "lifeworld-build.json").write_text("excluded")
    assert file_inventory(tmp_path, exclude=("lifeworld-build.json",)) == {
        "empty": {"kind": "directory"},
        "run": {
            "kind": "file",
            "sha256": hashlib.sha256(b"program\x00").hexdigest(),
            "executable": True,
        },
    }
    (tmp_path / "link").symlink_to(file)
    with pytest.raises(ValueError, match="symlink"):
        file_inventory(tmp_path)
