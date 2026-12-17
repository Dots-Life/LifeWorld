"""I-38: host-only code must not change the Engine identity (and staging matches)."""
import importlib.util
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harbor/scripts"))
import engine_source_identity as identity  # noqa: E402
import stage_engine_sources as stage  # noqa: E402


def _tree(tmp_path):
    root = tmp_path / "src"
    for d in identity.SOURCE_DIRECTORIES:
        shutil.copytree(ROOT / d, root / d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in identity.BUILD_INPUTS:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, root / name)
    return root


def test_host_only_edit_keeps_tag_engine_edit_changes_it(tmp_path):
    root = _tree(tmp_path)
    before = identity.content_tag(root)
    (root / "lifeworld/model_service/user_models.py").write_text("# host-only change\n")
    (root / "lifeworld/platform_service/supervisor.py").write_text("# host-only change\n")
    assert identity.content_tag(root) == before
    (root / "lifeworld/time_runtime/deadline.py").write_text("# engine-imported change\n")
    assert identity.content_tag(root) != before


def test_staging_excludes_exactly_the_host_only_code(tmp_path):
    root = _tree(tmp_path)
    out = tmp_path / "ctx"
    stage.stage_sources(root, out)
    for d in identity.HOST_ONLY_DIRECTORIES:
        assert not (out / d).exists()
    assert (out / "lifeworld/time_runtime/deadline.py").is_file()
    assert (out / "lifeworld/server").is_dir()


def test_excluded_packages_are_never_imported_by_engine_code():
    pattern = re.compile(r"lifeworld\.(model_service|platform_service|service_ingress)\b")
    offenders = []
    for path in (ROOT / "lifeworld").rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if any(rel.startswith(d + "/") for d in identity.HOST_ONLY_DIRECTORIES):
            continue
        if pattern.search(path.read_text(errors="ignore")):
            offenders.append(rel)
    assert offenders == []
