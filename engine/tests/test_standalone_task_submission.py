import json
from pathlib import Path
import zipfile

import pytest

from lifeworld.plugins.task_submission import (
    inspect_task,
    compile_task_submission,
    unpack_task,
)
from lifeworld.plugins.packaging import PackageBuildError


def test_task_archive_rejects_traversal_and_ambiguous_roots(tmp_path):
    source = tmp_path / "bad.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("../escape", "no")
    with pytest.raises(PackageBuildError, match="unsafe"):
        unpack_task(source, tmp_path / "unpacked")
    assert not (tmp_path / "escape").exists()
    source = tmp_path / "two.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("one/task.json", "{}")
        archive.writestr("two/task.json", "{}")
    with pytest.raises(PackageBuildError, match="one task.json"):
        unpack_task(source, tmp_path / "two")
