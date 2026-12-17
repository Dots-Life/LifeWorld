import http.client
import json
import logging
import os
import select
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from harbor.environments.lifeworld.engine_runtime import (
    EngineRuntimeConfig,
    LifeWorldEngineRuntime,
)


def _runtime(tmp_path, *, public_port=8080, gateway_port=8082):
    # GUI products are rendered from their sealed App manifests.
    for app_id in ("visa", "insurance"):
        app = tmp_path / "lifeworld-engine" / "apps" / app_id
        app.mkdir(parents=True, exist_ok=True)
        (app / "app.json").write_text(
            json.dumps({"schema_id": "lifeworld.app-package", "app_id": app_id})
        )
    return LifeWorldEngineRuntime(
        session_id="gateway-subscription-test",
        environment_dir=tmp_path,
        config=EngineRuntimeConfig.from_kwargs(
            {
                "engine_image": "registry.example/engine:test",
                "engine_task_artifact_root": str(tmp_path / "artifacts"),
                "engine_public_port": public_port,
                "engine_gateway_port": gateway_port,
                "engine_gui_apps": ["visa", "insurance", "bank"],
                "engine_app_interfaces": {
                    "visa": ["gui"],
                    "insurance": ["gui"],
                    "bank": ["cli"],
                },
                "engine_gui_hosts": {
                    "visa": "qiantong.cn",
                    "insurance": "andun.cn",
                    "bank": "dingxinbank.cn",
                },
            }
        ),
        logger=logging.getLogger(__name__),
    )


def test_subscription_route_belongs_only_to_its_gui_product(tmp_path):
    runtime = _runtime(tmp_path)
    config = runtime.render_gateway_config()
    visa = config.split("server_name qiantong.cn;", 1)[1].split("server_name", 1)[0]
    assert "location = /app-api/visa/changes {" in visa
    assert "/app-api/insurance/changes" not in visa
    assert "/app-api/bank/changes" not in config
    assert "location / { return 404; }" in visa
    assert "if ($request_method != GET) { return 405; }" in visa
    assert "proxy_buffering off;" in visa
    assert "proxy_cache off;" in visa
    assert "proxy_next_upstream off;" in visa
    assert "proxy_read_timeout 7d;" in visa
    assert "proxy_http_version 1.1;" in visa
    assert 'proxy_set_header Connection "";' in visa
    assert "gzip off;" in visa


def _unused_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def _live_gateway(tmp_path, monkeypatch):
    binary = os.environ.get("HARBOR_TEST_NGINX") or shutil.which("nginx")
    if binary is None:
        pytest.skip("real gateway regression requires nginx or HARBOR_TEST_NGINX")
    initial = b'event: change\ndata: {"revision":"first"}\n\n'
    following = b'event: change\ndata: {"revision":"second"}\n\n'
    release_following = threading.Event()
    release_end = threading.Event()
    requests = []

    class Upstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers["Host"]))
            if self.path.split("?", 1)[0].endswith("/changes"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                # Do not send X-Accel-Buffering: the gateway must disable its
                # own buffering even without an upstream implementation hint.
                self.end_headers()
                self.wfile.write(initial)
                self.wfile.flush()
                if release_following.wait(5):
                    self.wfile.write(following)
                    self.wfile.flush()
                release_end.wait(5)
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    gateway_port = _unused_port()
    native_port = _unused_port()
    monkeypatch.setattr(
        "harbor.environments.lifeworld.engine_runtime._NATIVE_GATEWAY_PORT", native_port
    )
    runtime = _runtime(
        tmp_path, public_port=upstream.server_port, gateway_port=gateway_port
    )
    config = runtime.render_gateway_config().replace(
        "pid /var/run/nginx.pid;", f"pid {tmp_path}/nginx.pid;"
    )
    config = config.replace(
        "http {",
        "http {\n"
        + "\n".join(
            f"    {name}_temp_path {tmp_path}/{name};"
            for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
        ),
        1,
    )
    config_path = tmp_path / "nginx.conf"
    config_path.write_text(config)
    process = subprocess.Popen(
        [
            str(Path(binary).resolve()),
            "-p",
            str(tmp_path) + "/",
            "-c",
            str(config_path),
            "-g",
            "daemon off; master_process off;",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5
        while True:
            assert process.poll() is None, process.communicate(timeout=1)[1].decode()
            try:
                with socket.create_connection(("127.0.0.1", gateway_port), timeout=0.1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    pytest.fail("isolated nginx did not start")
                time.sleep(0.01)
        yield gateway_port, requests, initial, following, release_following, release_end
    finally:
        release_following.set()
        release_end.set()
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)
        upstream.shutdown()
        upstream.server_close()
        worker.join(timeout=5)


def test_real_nginx_streams_each_change_before_upstream_closes(tmp_path, monkeypatch):
    with _live_gateway(tmp_path, monkeypatch) as gateway:
        port, requests, initial, following, release_following, release_end = gateway
        query = "views=%5b%7B%22operation%22%3A%22home%22%7D%5d&empty=&dup=1&dup=2"
        target = "/app-api/visa/changes?" + query
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", target, headers={"Host": "qiantong.cn"})
            response = connection.getresponse()
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/event-stream")
            assert response.read(len(initial)) == initial
            assert not release_end.is_set()
            assert requests == [(target, "qiantong.cn")]
            # A silent upstream stays connected without any gateway heartbeat.
            assert not select.select([response.fp], [], [], 0.05)[0]
            release_following.set()
            assert response.read(len(following)) == following
            assert not release_end.is_set()
            release_end.set()
            assert response.read() == b""
        finally:
            connection.close()


def test_real_nginx_keeps_method_host_app_and_surface_boundaries(tmp_path, monkeypatch):
    with _live_gateway(tmp_path, monkeypatch) as gateway:
        port, requests, *_ = gateway
        cases = [
            ("HEAD", "qiantong.cn", "/app-api/visa/changes", 405),
            ("POST", "qiantong.cn", "/app-api/visa/changes", 405),
            ("GET", "qiantong.cn", "/app-api/insurance/changes", 404),
            ("GET", "qiantong.cn", "/app-api/visa/changes/extra", 404),
            ("GET", "unknown.cn", "/app-api/visa/changes", 404),
            ("GET", "dingxinbank.cn", "/app-api/bank/changes", 404),
            ("GET", "qiantong.cn", "/native-time/state", 404),
            ("GET", "qiantong.cn", "/mcp/visa/tools", 404),
        ]
        for method, host, path, status in cases:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                connection.request(method, path, headers={"Host": host})
                response = connection.getresponse()
                assert response.status == status, (method, host, path)
                response.read()
            finally:
                connection.close()
        assert requests == []
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request(
                "GET", "/app-api/visa/call", headers={"Host": "qiantong.cn"}
            )
            response = connection.getresponse()
            assert response.status == 200
            assert response.read() == b"{}"
        finally:
            connection.close()
        assert requests == [("/app-api/visa/call", "qiantong.cn")]
