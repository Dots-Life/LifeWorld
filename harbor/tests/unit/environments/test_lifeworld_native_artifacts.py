import json
import logging
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.native_transfer import NativePersonaTransfer
from harbor.models.trial.config import ArtifactConfig
from harbor.trial.trial import Trial


@pytest.mark.asyncio
async def test_native_artifacts_probe_and_download_as_same_persona(tmp_path):
    source = tmp_path / "guest" / "Documents"
    source.mkdir(parents=True)
    document = source / "译件.docx"
    with ZipFile(document, "w") as archive:
        archive.writestr("word/document.xml", "<document>Invitation</document>")
    source_bytes = document.read_bytes()
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = None
    environment._cua_user = "resident"

    async def exec_probe(command, *, timeout_sec, user):
        # The sealed CUA account can act as the persona, but cannot become root.
        assert timeout_sec == 10
        return SimpleNamespace(return_code=0 if user == "resident" else 1)

    async def download_directory(source_dir, target_dir):
        if source_dir == "/logs/artifacts":
            return False
        assert source_dir == str(source)
        shutil.copytree(source, target_dir, dirs_exist_ok=True)
        return True

    environment.exec = AsyncMock(side_effect=exec_probe)
    environment._persona_transfer = SimpleNamespace(
        download_dir=AsyncMock(side_effect=download_directory),
        download_file=AsyncMock(
            side_effect=AssertionError("Directory treated as file")
        ),
    )
    trial = object.__new__(Trial)
    artifacts = tmp_path / "trial" / "artifacts"
    trial._trial_paths = SimpleNamespace(
        artifacts_dir=artifacts, artifacts_manifest_path=artifacts / "manifest.json"
    )
    trial._environment = environment
    trial._logger = logging.getLogger(__name__)
    trial.config = SimpleNamespace(
        artifacts=[ArtifactConfig(source=str(source), destination="pc/Documents")]
    )

    await trial._download_artifacts()

    assert (artifacts / "pc/Documents/译件.docx").read_bytes() == source_bytes
    entry = next(
        row
        for row in json.loads((artifacts / "manifest.json").read_text())
        if row["source"] == str(source)
    )
    assert entry["type"] == "directory"
    assert entry["status"] == "ok"
    assert environment.exec.await_args.kwargs["user"] == "resident"
    environment._persona_transfer.download_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["is_dir", "is_file"])
@pytest.mark.parametrize("sealed", [False, True])
async def test_path_probe_identity_matches_transfer_boundary(method, sealed):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = None
    environment._cua_user = "resident"
    environment._persona_transfer = SimpleNamespace() if sealed else None
    environment.exec = AsyncMock(return_value=SimpleNamespace(return_code=0))

    assert await getattr(environment, method)("/home/resident/My Files", user="root")

    call = environment.exec.await_args
    assert call.kwargs["user"] == ("resident" if sealed else "root")
    assert "'/home/resident/My Files'" in call.args[0]


@pytest.mark.asyncio
async def test_missing_directory_cannot_publish_successful_artifact(tmp_path):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = SimpleNamespace(
        terminal=True,
        snapshot_directory=AsyncMock(
            return_value={"archive": {"exists": False, "data_b64": None}}
        ),
    )
    environment._persona_transfer = NativePersonaTransfer(environment)

    with pytest.raises(FileNotFoundError, match="/home/resident/Documents"):
        await environment.download_dir("/home/resident/Documents", Path(tmp_path))


@pytest.mark.asyncio
async def test_terminal_artifact_type_comes_from_snapshot_without_guest_execution():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._native = SimpleNamespace(
        terminal=True,
        snapshot_stat=AsyncMock(
            side_effect=[
                {"entry": {"kind": "directory"}},
                {"entry": {"kind": "file"}},
                {"entry": {"kind": "missing"}},
            ]
        ),
    )
    environment.exec = AsyncMock(side_effect=AssertionError("guest is frozen"))
    assert await environment.is_dir("/home/user/Documents.v2", user="root")
    assert await environment.is_file("/home/user/report", user="root")
    assert not await environment.is_dir("/home/user/missing", user="root")
    environment.exec.assert_not_awaited()
