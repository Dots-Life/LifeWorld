import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = runpy.run_path(str(ROOT / "harbor/native_guest/build_runtime_bundle.py"))
build, runtime_sources = BUNDLE["build"], BUNDLE["runtime_sources"]
validate_runtime = BUNDLE["validate_runtime"]


@pytest.mark.parametrize("kind", ["missing", "empty", "partial"])
def test_incomplete_runtime_is_rejected_before_artifact_access(tmp_path, kind):
    source = tmp_path / "runtime"
    if kind != "missing":
        source.mkdir()
    if kind == "partial":
        (source / "host_daemon.py").write_text('raise RuntimeError("not a runtime")\n')
    # No artifact inputs are present: invalid source selection must fail first.
    with pytest.raises(ValueError, match="native runtime"):
        build(SimpleNamespace(runtime=source))


def test_current_host_runtime_inventory_contains_its_entrypoint_and_dependencies():
    source = Path(__file__).resolve().parents[1] / "lifeworld/time_runtime"
    values = runtime_sources(source)
    assert {
        "host_daemon.py",
        "daemon.py",
        "workspace.py",
        "http_gateway.py",
        "control.py",
        "snapshot.py",
        "file_discovery.py",
    } <= values.keys()
    assert values["host_daemon.py"] == (source / "host_daemon.py").read_bytes()


def test_sealed_entrypoint_cannot_borrow_development_dependencies(tmp_path):
    import h11

    interpreter = tmp_path / "python/bin/python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    runtime = tmp_path / "runtime/lifeworld/time_runtime"
    runtime.mkdir(parents=True)
    (runtime.parent / "__init__.py").write_text("")
    (runtime / "__init__.py").write_text("")
    (runtime / "host_daemon.py").write_text("import h11\n")
    # h11 is installed in the development interpreter, but absent from this
    # sealed runtime. The actual r85 failure must be caught before publication.
    with pytest.raises(ValueError, match="No module named 'h11'"):
        validate_runtime(tmp_path)
    shutil.copytree(Path(h11.__file__).parent, tmp_path / "runtime/h11")
    assert validate_runtime(tmp_path)["status"] == "ready"
