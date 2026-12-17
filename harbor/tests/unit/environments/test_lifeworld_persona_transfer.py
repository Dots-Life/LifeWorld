from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments.cua import shell as vm_shell
from harbor.environments.lifeworld.persona_transfer import PersonaFileTransport


def _transport(cua) -> PersonaFileTransport:
    return PersonaFileTransport(
        cua=cua,
        shell=vm_shell.for_os("linux", cua_user="desktop-accessibility"),
        persona_user="user",
        staging_root="/var/lib/desktop-control/harbor",
    )


@pytest.mark.asyncio
async def test_upload_stages_outside_persona_home_and_pipes_as_persona(tmp_path):
    source = tmp_path / "payload.txt"
    source.write_text("private payload", encoding="utf-8")
    success = SimpleNamespace(return_code=0, stdout="", stderr="")
    cua = SimpleNamespace(
        write_text=AsyncMock(),
        run_command=AsyncMock(return_value=success),
    )

    await _transport(cua).upload_file(source, "/home/user/Documents/payload.txt")

    staged_path = cua.write_text.await_args.args[0]
    assert staged_path.startswith("/var/lib/desktop-control/harbor/upload-")
    assert not staged_path.startswith("/home/user")
    transfer_command = cua.run_command.await_args_list[0].args[0]
    assert "sudo -n -H -u user" in transfer_command
    assert "/home/user/Documents/payload.txt" in transfer_command
    assert "/var/lib/desktop-control/harbor/upload-" in transfer_command


@pytest.mark.asyncio
async def test_read_range_stages_persona_output_in_control_directory():
    success = SimpleNamespace(return_code=0, stdout="", stderr="")
    cua = SimpleNamespace(
        run_command=AsyncMock(return_value=success),
        read_bytes=AsyncMock(return_value=b"abc"),
    )

    data = await _transport(cua).read_file_range(
        "/home/user/.config/Claude/logs/claude-code.txt", offset=2, length=10
    )

    assert data == b"abc"
    stage_command = cua.run_command.await_args_list[0].args[0]
    assert "sudo -n -H -u user" in stage_command
    assert "iflag=skip_bytes,count_bytes" in stage_command
    assert "/var/lib/desktop-control/harbor/range-" in stage_command
    assert cua.read_bytes.await_args.args[0].startswith(
        "/var/lib/desktop-control/harbor/range-"
    )


@pytest.mark.asyncio
async def test_missing_persona_directory_is_reported_without_direct_file_access(
    tmp_path,
):
    missing = SimpleNamespace(return_code=44, stdout="", stderr="")
    success = SimpleNamespace(return_code=0, stdout="", stderr="")
    cua = SimpleNamespace(run_command=AsyncMock(side_effect=[missing, success]))

    downloaded = await _transport(cua).download_dir(
        "/home/user/.config/Claude/logs", tmp_path / "logs"
    )

    assert downloaded is False
    command = cua.run_command.await_args_list[0].args[0]
    assert "sudo -n -H -u user" in command
    assert "/home/user/.config/Claude/logs" in command
