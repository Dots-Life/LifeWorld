"""Metadata-only selection against the same mounted persona snapshot boundary."""

import os

import pytest

from lifeworld.time_runtime.file_discovery import discover_files
from lifeworld.time_runtime.snapshot import FrozenFilesystem


def policy(**limits):
    return dict(
        extensions=[".xlsx"],
        max_files=8,
        max_total_bytes=1024,
        max_depth=2,
        max_directories=8,
        max_entries=100,
        **limits,
    )


def test_frozen_discovery_has_no_links_hidden_files_devices_or_document_bytes(tmp_path):
    folder = tmp_path / "home/user/Documents"
    folder.mkdir(parents=True)
    (folder / "账目.xlsx").write_bytes(b"actual bytes stay private")
    (folder / "其他.txt").write_text("unrelated")
    (folder / ".private.xlsx").write_text("hidden")
    (folder / "outside.xlsx").symlink_to("/etc/passwd")
    os.mkfifo(folder / "fifo.xlsx")
    (folder / "archive").mkdir()
    (folder / "archive/旧账.xlsx").write_text("old")
    (folder / ".cache").mkdir()
    (folder / ".cache/hidden.xlsx").write_text("hidden")
    snapshot = object.__new__(FrozenFilesystem)
    snapshot.root, snapshot.mounted = tmp_path, True
    result = snapshot.discover("/home/user/Documents", policy())
    assert result["status"] == "listed"
    assert result["files"] == [
        {"path": "/home/user/Documents/archive/旧账.xlsx", "size_bytes": 3},
        {
            "path": "/home/user/Documents/账目.xlsx",
            "size_bytes": len(b"actual bytes stay private"),
        },
    ]
    assert "actual bytes" not in str(result)
    assert result["directory_count"] == 2
    snapshot.mounted = False
    with pytest.raises(RuntimeError):
        snapshot.discover("/home/user/Documents", policy())


@pytest.mark.parametrize(
    "limit,value,reason",
    [
        ("max_files", 1, "file_count_limit"),
        ("max_total_bytes", 1, "total_byte_limit"),
        ("max_directories", 1, "directory_limit"),
        ("max_entries", 1, "entry_limit"),
    ],
)
def test_discovery_fails_closed_at_each_bound(tmp_path, limit, value, reason):
    folder = tmp_path / "home/user/Documents"
    folder.mkdir(parents=True)
    (folder / "a.xlsx").write_text("first")
    (folder / "b.xlsx").write_text("second")
    (folder / "nested").mkdir()
    selected = policy()
    selected[limit] = value
    result = discover_files(tmp_path, "/home/user/Documents", selected)
    assert result["status"] == "limit_exceeded" and result["files"] == []
    assert result["error"] == reason


def test_discovery_depth_permissions_and_closed_paths(tmp_path):
    folder = tmp_path / "home/user/Documents"
    folder.mkdir(parents=True)
    (folder / "a.xlsx").write_text("a")
    (folder / "nested").mkdir()
    (folder / "nested/b.xlsx").write_text("b")
    selected = policy()
    selected["max_depth"] = 0
    assert len(discover_files(tmp_path, "/home/user/Documents", selected)["files"]) == 1
    (folder / "nested").chmod(0o700)
    result = discover_files(tmp_path, "/home/user/Documents", policy())
    assert result["status"] == "unreadable" and result["files"] == []
    (folder / "nested").chmod(0o755)
    (tmp_path / "home/user/linked").symlink_to(folder)
    assert (
        discover_files(tmp_path, "/home/user/linked", policy())["status"]
        == "unsafe_path"
    )
    for path in ["/etc", "/home/other", "/home/user/../user", "/home/user/.ssh"]:
        with pytest.raises(ValueError):
            discover_files(tmp_path, path, policy())
    for extra in [dict(policy(), execute=True), dict(policy(), max_depth=100)]:
        with pytest.raises(ValueError):
            discover_files(tmp_path, "/home/user/Documents", extra)


def test_implicit_document_policy_is_accepted_by_engine_discovery(tmp_path):
    from lifeworld.task_package.artifact_schema import (
        implicit_document_policy,
        validate_artifacts,
    )

    specs = validate_artifacts(
        [
            dict(
                id="delivery",
                target=dict(root="documents", path="生活事务/办理结果.md"),
                format="text",
                initial_state="absent",
                target_required=False,
            )
        ]
    )
    implicit = implicit_document_policy(specs)
    folder = tmp_path / "home/user/Documents/运营测评"
    folder.mkdir(parents=True)
    (folder / "报告.md").write_text("报告")
    (folder / "报告.PDF").write_bytes(b"%PDF")
    (folder / "脚本.py").write_text("ignored")
    for root in implicit["roots"]:
        selected = dict(
            extensions=implicit["extensions"],
            max_files=implicit["max_files"],
            max_total_bytes=implicit["max_total_bytes"],
            max_depth=root["max_depth"],
            max_directories=implicit["max_directories"],
            max_entries=implicit["max_entries"],
        )
        result = discover_files(tmp_path, "/home/user", selected)
        assert result["status"] == "listed"
    result = discover_files(
        tmp_path, "/home/user/Documents", dict(selected, max_depth=5)
    )
    assert [row["path"].rsplit("/", 1)[1] for row in result["files"]] == [
        "报告.PDF",
        "报告.md",
    ]
    declared = {key: value for key, value in specs[0].items() if key != "target_required"}
    explicit = [dict(declared, candidates=dict(roots=[dict(root="home", path_prefix="")]))]
    assert implicit_document_policy(validate_artifacts([declared])) is None
    assert implicit_document_policy(validate_artifacts(explicit)) is None
