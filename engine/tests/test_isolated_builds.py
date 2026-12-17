"""Real build hooks, test collection and wheel dependencies cross no host boundary."""

from io import BytesIO
from pathlib import Path
import subprocess
import sys
import shutil
import textwrap
import threading
import zipfile
import tarfile
from functools import partial
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import pytest

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.package_runtime.build import run_author_tests, requirements
from lifeworld.package_runtime.plugin import load_plugin
from lifeworld.plugins.packaging import PackageBuildError
from lifeworld.plugins.python_build import build_project, _download
from lifeworld.plugins.runtime import install_plugin


ROOT = Path(__file__).resolve().parents[1]


def test_concurrent_cold_sandboxes_keep_one_live_base_directory():
    # A fresh interpreter is essential: a warm cache cannot expose the race.
    script = """
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from lifeworld.package_runtime.source import IsolatedRuntime
barrier = Barrier(4)
def make(index):
    barrier.wait()
    return IsolatedRuntime()
with ThreadPoolExecutor(max_workers=4) as executor:
    runtimes = list(executor.map(make, range(4)))
assert len({runtime.base.name for runtime in runtimes}) == 1
assert len({runtime.root for runtime in runtimes}) == 4
for runtime in runtimes:
    assert Path(runtime.base.name).is_dir()
    assert (runtime.root / 'sdk/worldengine_sdk/__init__.py').is_file()
    assert (runtime.root / 'runtime/worker_build.py').is_file()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def project(tmp_path, *, dependencies=()):
    output = tmp_path / "build"
    package = output / "source/src/document_sample"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("VALUE = 7\n")
    source = output / "source"
    (source / "pyproject.toml").write_text(
        '[build-system]\nrequires=["setuptools>=65", "wheel"]\n'
        'build-backend="setuptools.build_meta"\n'
        '[project]\nname="isolated-document-sample"\nversion="1.0.0"\n'
        f"dependencies={list(dependencies)!r}\n"
        '[tool.setuptools.packages.find]\nwhere=["src"]\n'
        '[tool.setuptools.package-data]\n"*"=["fonts/*.ttc", "fonts/LICENSE.txt"]\n'
    )
    return source, output, package


def probe(secret):
    return textwrap.dedent(f"""
        import os, socket, importlib, ctypes
        def denied(call):
            try:
                call()
            except (OSError, ImportError):
                return True
            return False
        assert os.getuid() == 65534
        assert denied(lambda: open({str(secret)!r}).read())
        assert denied(lambda: importlib.import_module('lifeworld'))
        assert denied(lambda: open('/proc/self/environ').read())
        assert denied(lambda: open('/sdk/worldengine_sdk/injected.py', 'w'))
        assert denied(socket.socket)
        assert denied(os.fork)
        assert 'BUILD_HOST_SECRET' not in os.environ
        assert ctypes.CDLL(None).socket(2, 1, 0) == -1
    """)


def test_setup_and_test_collection_are_confined_and_use_installed_package(
    tmp_path, monkeypatch
):
    source, output, _ = project(tmp_path)
    secret = tmp_path / "host-secret"
    secret.write_text("keep private")
    monkeypatch.setenv("BUILD_HOST_SECRET", "keep private")
    (source / "setup.py").write_text(
        probe(secret) + "\nfrom setuptools import setup\nsetup()\n"
    )
    (source / "tests").mkdir()
    (source / "tests/conftest.py").write_text(probe(secret))
    (source / "tests/test_value.py").write_text(
        "from document_sample import VALUE\n"
        "def test_value(tmp_path):\n"
        "    assert VALUE == 7\n"
        "    (tmp_path / 'file').write_text('author scratch')\n"
    )
    lock = build_project(source, output)
    assert lock["build_toolchain"]["installed_digest"]
    run_author_tests(source, output, datasets={})
    assert "1 passed" in (output / "tests.log").read_text()
    assert not (source / "build").exists()
    assert not (source / "src/isolated_document_sample.egg-info").exists()
    assert secret.read_text() == "keep private"


def test_author_test_failure_is_an_owned_build_failure(tmp_path):
    source, output, _ = project(tmp_path)
    (source / "tests").mkdir()
    (source / "tests/test_failure.py").write_text(
        "def test_failure():\n    assert False, 'author failure'\n"
    )
    build_project(source, output)
    with pytest.raises(PackageBuildError) as error:
        run_author_tests(source, output, datasets={})
    assert error.value.stage == "tests"
    assert "author failure" in (output / "tests.log").read_text()


def test_local_source_link_is_rejected_before_the_build_copy(tmp_path):
    from lifeworld.plugins.compiler import compile_package

    source, _, _ = project(tmp_path)
    secret = tmp_path / "secret"
    secret.write_text("private contents")
    (source / "linked-private-data").symlink_to(secret)
    target = tmp_path / "published"
    with pytest.raises(PackageBuildError, match="without symlinks"):
        compile_package(source, target)
    assert not (target / "input/linked-private-data").exists()
    assert secret.read_text() == "private contents"


def test_compile_package_stages_intermediates_locally_and_supports_cache_reuse(tmp_path):
    import json
    from lifeworld.core.events import ENGINE_VERSION
    from lifeworld.plugins.compiler import compile_package

    source, _, package = project(tmp_path)
    (package / "plugin.py").write_text(
        "from worldengine_sdk import Plugin\n"
        "plugin = Plugin()\n"
    )
    (source / "SUBMISSION.md").write_text("# Sample component\n")
    (source / "worldengine.json").write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.python-package",
                "engine_version": ENGINE_VERSION,
                "package_id": "isolated-document-sample",
                "version": "1.0.0",
                "release_id": "isolated-document-sample-1",
                "kind": "component",
                "display_name": "Isolated Sample",
                "entrypoint": "document_sample.plugin:plugin",
                "templates": ["default"],
            }
        )
    )
    (source / "client").mkdir()
    (source / "client/heavy.bin").write_bytes(b"x" * 4096)

    first_output = tmp_path / "build-1"
    report1 = compile_package(source, first_output)
    assert report1["status"] == "compiled"
    assert not (first_output / "upload").exists()
    assert not (first_output / "input").exists()
    assert not (first_output / "source/client").exists()
    assert (first_output / "python-build.json").is_file()
    assert (first_output / "source/python.lock.json").is_file()
    assert (first_output / "source/python").is_dir()
    assert (first_output / "wheels").is_dir()
    assert (first_output / "artifact.lock.json").is_file()

    second_output = tmp_path / "build-2"
    report2 = compile_package(source, second_output, package_build=first_output)
    assert report2["status"] == "compiled"
    assert report2["artifact_digest"] == report1["artifact_digest"]


@pytest.mark.parametrize(
    "value",
    [
        "--index-url=https://example.invalid",
        "thing @ file:///private",
        "thing @ https://example.invalid/code.tar.gz",
    ],
)
def test_dependency_values_cannot_inject_downloader_options_or_source_builds(value):
    with pytest.raises(ValueError):
        requirements([value])


def test_transitive_source_url_cannot_execute_a_build_hook_on_the_host(
    tmp_path, monkeypatch
):
    index = tmp_path / "index"
    index.mkdir()
    handler = partial(SimpleHTTPRequestHandler, directory=str(index))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    sentinel = tmp_path / "host-executed"
    code = f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('executed')\nfrom setuptools import setup\nsetup(name='forbidden', version='1.0')\n".encode()
    with tarfile.open(index / "forbidden.tar.gz", "w:gz") as archive:
        member = tarfile.TarInfo("forbidden-1.0/setup.py")
        member.size = len(code)
        archive.addfile(member, BytesIO(code))
    name = "resolver_probe-1.0-py3-none-any.whl"
    with zipfile.ZipFile(index / name, "w") as archive:
        archive.writestr(
            "resolver_probe-1.0.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: resolver-probe\nVersion: 1.0\nRequires-Dist: forbidden @ {base}/forbidden.tar.gz\n\n",
        )
        archive.writestr(
            "resolver_probe-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    simple = index / "simple/resolver-probe"
    simple.mkdir(parents=True)
    (simple / "index.html").write_text(f'<a href="/{name}">{name}</a>')
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    monkeypatch.setenv("PIP_INDEX_URL", base + "/simple")
    monkeypatch.delenv("PIP_EXTRA_INDEX_URL", raising=False)
    try:
        with pytest.raises(PackageBuildError):
            _download(["resolver-probe==1.0"], wheels, tmp_path, stage="dependencies")
        assert not sentinel.exists()
        assert (
            "source preparation is disabled"
            in (tmp_path / "dependencies.log").read_text()
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_locked_pdf_libraries_and_bundled_font_generate_real_chinese_document(tmp_path):
    from pypdf import PdfReader

    source, output, package = project(
        tmp_path, dependencies=("reportlab==5.0.1", "pypdf==6.19.0")
    )
    common = ROOT / "tools/authoring/lib"
    shutil.copy2(common / "document_layout.py", package / "document_layout.py")
    shutil.copytree(common / "fonts", package / "fonts")
    (package / "__init__.py").write_text(
        textwrap.dedent("""
        from worldengine_sdk import Plugin
        from .document_layout import pdf
        def create():
            plugin = Plugin()
            @plugin.command("document.issue")
            def issue(ctx, request):
                with ctx.transaction() as tx:
                    content = pdf(["账户交易明细", "持有人：王宁", "工资入账 12000.00 元"], created_at="2026-09-29T10:00:00+08:00")
                    handle = ctx.files.put("账户交易明细.pdf", content)
                    return tx.finish(handle)
            return plugin
    """)
    )
    lock = build_project(source, output)
    assert any(w["filename"].startswith("reportlab-") for w in lock["wheels"])
    world = World()
    world.ctx.documents = ScopedDocumentStore(tmp_path / "documents")
    runtime = install_plugin(
        world,
        load_plugin(source, "document_sample:create"),
        package_id="document-provider",
    )
    handle = runtime.command("document.issue", {}, actor_id="customer")
    content = world.ctx.documents.read(
        handle["document_id"], owner_id="customer", app_id="document-provider"
    )
    assert content.startswith(b"%PDF-")
    parsed = PdfReader(BytesIO(content))
    text = "".join(page.extract_text() for page in parsed.pages)
    assert "账户交易明细" in text and "王宁" in text and "12000.00" in text
    assert parsed.metadata["/CreationDate"] == "D:20260929100000+08'00'"
    assert parsed.metadata["/Producer"] == "账户交易明细 文档服务"
    assert "ReportLab" not in parsed.metadata["/Producer"]
    assert parsed.metadata["/Creator"] == "账户交易明细 文档服务"
    assert any(
        "/FontDescriptor" in font.get_object()
        and "/FontFile2" in font.get_object()["/FontDescriptor"]
        for page in parsed.pages
        for font in page["/Resources"]["/Font"].values()
    )
