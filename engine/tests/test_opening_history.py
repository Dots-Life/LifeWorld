"""Task-owned history uses real business operations and survives portable loading."""

import json
import shutil
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package import (
    compile_task_package,
    build_task_world,
    load_engine_bundle,
)
from lifeworld.opening.plan import compile_opening

ROOT = Path(__file__).resolve().parents[1]


def test_history_generator_has_no_network_or_file_write_api(tmp_path):
    (tmp_path / "history.py").write_text("""def build(h):
    open("unwanted", "w").write("no")
""")
    declaration = dict(
        program="history.py",
        starts_at="2026-09-01T08:25:00+08:00",
        parameters={},
        max_steps=20,
        max_moments=20,
    )
    with pytest.raises(AppPackageError, match="read-only"):
        compile_opening(
            tmp_path, declaration, seed=1, handoff_at="2026-09-01T08:30:00+08:00"
        )
    assert not (tmp_path / "unwanted").exists()


def test_history_budget_error_identifies_stage_and_consumption():
    from types import SimpleNamespace
    from lifeworld.opening.executor import _advance

    world = SimpleNamespace(clock=SimpleNamespace(seconds=lambda: 120), _settled_to=120)
    with pytest.raises(AppPackageError) as caught:
        _advance(
            world, 600, [0], stage="payment-3 @ 2026-09-01T09:00:00+08:00", limit=2
        )
    message = str(caught.value)
    assert "payment-3" in message
    assert "used_moments=2" in message
    assert "max_moments=2" in message
    assert "settled_to=120" in message
    assert "target_world_sec=600" in message
