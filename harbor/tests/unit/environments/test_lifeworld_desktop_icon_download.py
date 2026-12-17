"""Exercise the generated icon GET against real transient HTTP responses."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shlex
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.environment import (
    DesktopApp,
    LifeWorldCuaEnvironment,
)


async def download_command():
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._browser_command = ("google-chrome", "--no-first-run", "{url}")
    environment._gui_apps = (
        DesktopApp("reno", "造家", "zaojia.cn", "application-reno"),
    )
    environment._cua_user = "user"
    environment._engine = SimpleNamespace(public_base_url="http://fixture.invalid")
    environment._cua = SimpleNamespace(
        run_command=AsyncMock(return_value=SimpleNamespace(return_code=0))
    )
    environment.shell_dialect = SimpleNamespace(wrap=lambda value: value)
    await environment._install_app_launchers()
    script = shlex.split(environment.cua.run_command.await_args.args[0])[2]
    return shlex.split(
        next(
            part.strip()
            for part in script.split(";")
            if part.strip().startswith("curl ")
        )
    )


@pytest.mark.parametrize("statuses", [(502, 502, 200), (503, 503, 503), (404,)])
async def test_icon_get_recovers_transient_gateway_without_hiding_failure(
    tmp_path, statuses
):
    command = await download_command()
    requests = []
    icon = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="8" height="8"/></svg>'

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.command, self.path, self.headers.get("Host")))
            status = statuses[min(len(requests) - 1, len(statuses) - 1)]
            body = icon if status == 200 else b"gateway unavailable"
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    destination = tmp_path / "icon.svg"
    command[command.index("--output") + 1] = str(destination)
    command = [
        part.replace("http://192.168.254.1/", f"http://127.0.0.1:{server.server_port}/")
        for part in command
    ]
    command += ["--noproxy", "*"]
    thread.start()
    try:
        completed = subprocess.run(command, capture_output=True, timeout=10)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert len(requests) == len(statuses)
    assert all(
        request == ("GET", "/gui/assets/icons/reno.svg", "zaojia.cn")
        for request in requests
    )
    assert (completed.returncode == 0) == (statuses[-1] == 200)
    if completed.returncode == 0:
        assert destination.read_bytes() == icon
    else:
        assert not destination.exists() or not Path(destination).read_bytes()
