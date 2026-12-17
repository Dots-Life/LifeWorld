"""The native bundle server keeps serving when its log cannot be written (R139)."""

import errno
import hashlib
import importlib.util
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _server_module():
    spec = importlib.util.spec_from_file_location(
        "serve_native_bundle", ROOT / "harbor/scripts/serve_native_bundle.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StaleLog:
    """stderr after the CPFS log file it pointed to was replaced."""

    def write(self, _data):
        raise OSError(errno.ESTALE, "Stale file handle")

    def flush(self):
        raise OSError(errno.ESTALE, "Stale file handle")


@pytest.fixture
def server(tmp_path):
    module = _server_module()
    data = b"bundle-bytes" * 1000
    name = hashlib.sha256(data).hexdigest() + ".tar.zst"
    (tmp_path / name).write_bytes(data)
    module.BundleHandler.bundles = {name: tmp_path / name}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), module.BundleHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    # pytest captures sys.stderr per test; replace the object the handler
    # really writes to (http.server reads the sys module attribute).
    import sys

    real = sys.stderr
    sys.stderr = StaleLog()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/", name, data
    finally:
        sys.stderr = real
        httpd.shutdown()


def test_full_and_range_downloads_survive_a_stale_log(server):
    base, name, data = server
    with urllib.request.urlopen(base + name, timeout=10) as response:
        assert response.status == 200 and response.read() == data
    request = urllib.request.Request(base + name, headers={"Range": "bytes=0-99"})
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.status == 206 and response.read() == data[:100]


def test_missing_bundle_still_gets_an_answer(server):
    base, _name, _data = server
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(base + "0" * 64 + ".tar.zst", timeout=10)
    assert error.value.code == 404


def test_readiness_fails_if_a_required_local_bundle_is_lost(server, tmp_path):
    base, name, _data = server
    with urllib.request.urlopen(base + "healthz", timeout=10) as response:
        assert response.status == 200
    (tmp_path / name).unlink()
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(base + "healthz", timeout=10)
    assert error.value.code == 503
