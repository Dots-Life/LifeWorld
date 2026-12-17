"""A native guest may verify image inputs, never install missing ones at runtime."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor_cua.native_setup import install_native_source


@pytest.mark.asyncio
@pytest.mark.parametrize("return_code", [0, 1, 3])
async def test_native_source_check_never_requests_root_or_repairs_the_image(
    tmp_path, return_code
):
    source = tmp_path / "client.py"
    source.write_text("print('immutable client')\n")
    environment = SimpleNamespace(
        default_user="user",
        open_native_process=AsyncMock(),
        exec=AsyncMock(return_value=SimpleNamespace(return_code=return_code)),
    )
    if return_code:
        with pytest.raises(RuntimeError, match="exact preinstalled"):
            await install_native_source(
                environment, source, "/usr/local/lib/client.py", owner="root"
            )
    else:
        await install_native_source(
            environment, source, "/usr/local/lib/client.py", owner="root"
        )
    environment.exec.assert_awaited_once()
    assert environment.exec.await_args.kwargs["user"] == "user"
    assert "os.open" not in environment.exec.await_args.args[0]


async def test_primary_launch_preserves_credential_only_for_harness(tmp_path):
    import os
    import subprocess
    import sys
    import shlex
    from harbor_cua.native_setup import native_launch_argv

    check = "import os; assert 'DESKTOP_MODEL_API_KEY' not in os.environ"
    import hashlib

    expected = hashlib.sha256(b"fixture-only").hexdigest()
    child = (
        "import os,hashlib; assert hashlib.sha256(os.environ['DESKTOP_MODEL_API_KEY'].encode()).hexdigest()=="
        + repr(expected)
        + "; print('primary-auth-kept')"
    )
    argv = native_launch_argv(
        [sys.executable, "-c", child],
        [shlex.quote(sys.executable) + " -c " + shlex.quote(check)],
    )
    result = subprocess.run(
        argv,
        env={**os.environ, "DESKTOP_MODEL_API_KEY": "fixture-only"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "primary-auth-kept"
    assert "fixture-only" not in repr(argv)


def test_primary_launch_argv_names_no_platform_credentials():
    from harbor_cua.native_setup import native_launch_argv

    text = repr(native_launch_argv(["/bin/true"], ["true"])).lower()
    assert "lifeworld" not in text
    assert "harbor" not in text
