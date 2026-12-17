"""Source promotion uses real disposable Git repositories, never installed packages."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import py_compile
import sys
from pathlib import Path
import subprocess
import zipfile

import pytest

from lifeworld.plugins import promotion
from lifeworld.plugins.promotion import PromotionError, promote_package


ROOT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "engine"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Promotion Test")
    git(repo, "config", "user.email", "promotion@example.invalid")
    (repo / "unrelated.txt").write_text("committed\n")
    (repo / ".gitignore").write_text("*.cache\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "baseline")
    return repo


def test_busy_repository_has_bounded_owned_error(repository):
    with promotion._repository_lock(repository / ".git"):
        with pytest.raises(PromotionError, match="Another source promotion"):
            with promotion._repository_lock(repository / ".git", timeout=0.01):
                pytest.fail("lock must not be acquired")


def generated_cache(target, tmp_path, kind="pyc", text="value = 1"):
    if kind == "pyc":
        source = tmp_path / "bytecode-input.py"
        source.write_text(text)
        cache = (
            target
            / "src"
            / "we_bank"
            / "__pycache__"
            / f"office.{sys.implementation.cache_tag}.pyc"
        )
        cache.parent.mkdir(parents=True, exist_ok=True)
        py_compile.compile(str(source), cfile=str(cache), doraise=True)
    elif kind == "pytest":
        cache = target / ".pytest_cache/v/cache/nodeids"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("[]")
    else:
        cache = target / ".ruff_cache/0.14.0/123456789"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"tool-cache")
    return cache
