"""Shared pytest fixtures for harbor tests."""

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


# The World Engine (``lifeworld``) lives in ../engine of this repository.
# Fresh worker interpreters (model evidence, judge scoring) inherit
# PYTHONPATH, not sys.path, so export the same root.
_ENGINE_ROOT = str(Path(__file__).resolve().parents[2] / "engine")
if Path(_ENGINE_ROOT).is_dir():
    if _ENGINE_ROOT not in sys.path:
        sys.path.insert(0, _ENGINE_ROOT)
    import os as _os

    _existing = [p for p in _os.environ.get("PYTHONPATH", "").split(_os.pathsep) if p]
    _os.environ["PYTHONPATH"] = _os.pathsep.join(
        [_ENGINE_ROOT] + [p for p in _existing if p != _ENGINE_ROOT]
    )


@pytest.fixture(scope="session")
def event_loop_policy():
    """Use ProactorEventLoop on Windows to support asyncio subprocess.

    On Windows, the default SelectorEventLoop does not support subprocess
    operations. The ProactorEventLoop is required for asyncio.create_subprocess_exec
    and asyncio.create_subprocess_shell to work.
    """
    if sys.platform == "win32":
        return asyncio.WindowsProactorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture
def temp_dir():
    """Create a temporary directory for test files."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        yield Path(tmp_dir)


@pytest.fixture
def mock_environment():
    """Create a mock environment for testing."""
    env = AsyncMock()
    env.exec.return_value = AsyncMock(return_code=0, stdout="", stderr="")
    env.upload_file.return_value = None
    return env


@pytest.fixture
def mock_logs_dir(temp_dir):
    """Create a temporary logs directory."""
    logs_dir = temp_dir / "logs"
    logs_dir.mkdir()
    return logs_dir


def run_validator_cli(trajectory_path: Path, extra_args: list[str] | None = None):
    """Run the trajectory validator CLI on a file.

    Args:
        trajectory_path: Path to the trajectory file to validate.
        extra_args: Optional list of additional CLI arguments.

    Returns:
        Tuple of (returncode, stdout, stderr)
    """
    cmd = [
        sys.executable,
        "-m",
        "harbor.utils.trajectory_validator",
        str(trajectory_path),
    ]
    if extra_args:
        cmd.extend(extra_args)

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
    )
    return result.returncode, result.stdout, result.stderr
