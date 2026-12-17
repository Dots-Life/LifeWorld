"""A new launch must not overwrite task inputs retained by an older trajectory."""

import json
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def suite_module():
    return runpy.run_path(str(ROOT / "harbor/scripts/organize_suites.py"))


def write_case(root):
    case = root / "example-task"
    case.mkdir(parents=True)
    (case / "task.toml").write_text('version="current"')
    (case / "instruction.md").write_text("Original instructions")
    (case / "data.bin").write_bytes(b"immutable input")
    return case


def test_suite_move_preserves_inputs_and_updates_only_backed_up_config_paths(tmp_path):
    module = suite_module()
    suite = tmp_path / "cua-suite-old"
    case = write_case(suite)
    (tmp_path / "runs").mkdir()
    history = tmp_path / "runs/config.json"
    history.write_text(json.dumps({"task": {"path": str(case)}, "score": 0.7}))
    before, mtime = history.read_bytes(), history.stat().st_mtime_ns
    plan = module["organize"](tmp_path)
    assert len(plan["moves"]) == 1 and suite.is_dir()
    report = module["organize"](tmp_path, True)
    relocated = tmp_path / "suite/archive/cua-suite-old/example-task"
    assert not suite.exists()
    assert relocated.joinpath("data.bin").read_bytes() == b"immutable input"
    assert json.loads(history.read_text()) == {
        "task": {"path": str(relocated)},
        "score": 0.7,
    }
    assert history.stat().st_mtime_ns == mtime
    assert (Path(report["backup"]) / "original-configs/0").read_bytes() == before
    assert module["organize"](tmp_path, True)["moves"] == []


def test_existing_plural_storage_and_top_level_links_are_consolidated(tmp_path):
    module = suite_module()
    write_case(tmp_path / "suites/archive/suite")
    active = write_case(tmp_path / "suites/cua-suite-current/launch")
    write_case(tmp_path / "suites/archive/cua-suite-old")
    (tmp_path / "suite").symlink_to("suites/archive/suite")
    (tmp_path / "cua-suite-old").symlink_to("suites/archive/cua-suite-old")
    (tmp_path / "runs").mkdir()
    config = tmp_path / "runs/run.yaml"
    config.write_text(f"datasets:\n  - path: {active.parent}\n")
    report = module["organize"](tmp_path, True)
    assert (tmp_path / "suite").is_dir() and not (tmp_path / "suite").is_symlink()
    assert (tmp_path / "suites").is_symlink()
    assert active.joinpath("instruction.md").read_text() == "Original instructions"
    assert (tmp_path / "suite/example-task/data.bin").read_bytes() == b"immutable input"
    assert not (tmp_path / "cua-suite-old").exists()
    assert "/suite/cua-suite-current/launch" in config.read_text()
    assert report["removed_top_level_links"] == [str(tmp_path / "cua-suite-old")]
    again = module["organize"](tmp_path, True)
    assert again["moves"] == [] and again["relocated_configuration_files"] == []


def test_run_local_suites_keep_forwarding_paths_without_changing_sealed_inputs(
    tmp_path,
):
    module = suite_module()
    old = write_case(tmp_path / "runs/consultation/gui-suite")
    report = module["organize"](tmp_path, True)
    new = tmp_path / "suite/runs/consultation/gui-suite/example-task"
    assert (old.parent).is_symlink()
    assert old.resolve() == new
    assert old.joinpath("data.bin").read_bytes() == b"immutable input"
    assert report["moves"][0]["retained_link"] is True


def test_collision_is_rejected_before_any_source_is_moved(tmp_path):
    import pytest

    module = suite_module()
    write_case(tmp_path / "cua-suite-old")
    write_case(tmp_path / "suite/archive/cua-suite-old")
    with pytest.raises(FileExistsError):
        module["organize"](tmp_path, True)
    assert (tmp_path / "cua-suite-old/example-task/task.toml").is_file()
    assert not (tmp_path / "runs").exists()


def test_old_singular_collection_is_preserved_inside_new_storage(tmp_path):
    module = suite_module()
    write_case(tmp_path / "suite")
    report = module["organize"](tmp_path, True)
    assert (tmp_path / "suite/archive/suite/example-task/data.bin").is_file()
    assert (tmp_path / "suite/example-task").is_symlink()
    assert report["path_mapping"][str(tmp_path / "suite")] == str(
        tmp_path / "suite/archive/suite"
    )
    assert module["organize"](tmp_path, True)["moves"] == []


def test_explicit_configuration_list_handles_a_datasets_parent(tmp_path):
    module = suite_module()
    root = tmp_path / "datasets/project/harbor"
    case = write_case(root / "cua-suite-old")
    (root / "runs").mkdir()
    config = root / "runs/config.json"
    config.write_text(json.dumps({"task": {"path": str(case)}}))
    result = module["organize"](root, True, configuration_files=[config])
    assert result["relocated_configuration_files"] == [str(config)]
    assert json.loads(config.read_text())["task"]["path"] == str(
        root / "suite/archive/cua-suite-old/example-task"
    )
