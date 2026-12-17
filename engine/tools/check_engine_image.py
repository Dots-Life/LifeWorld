"""Validate package execution inside an Engine image before publishing it."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from importlib.metadata import version

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from io import BytesIO

from lifeworld.apps.document_evidence import extract_document_text

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.package_runtime.plugin import load_plugin
import lifeworld.package_runtime.confinement as confinement
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import PluginError

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("profile", choices=["runtime", "build"])
profile = parser.parse_args().profile
result = {"profile": profile, "host_uid": os.getuid(), "pdf_evidence_parser": version("pypdf")}
assert result["pdf_evidence_parser"] == "5.9.0"
pdf_writer = PdfWriter()
pdf_page = pdf_writer.add_blank_page(width=300, height=120)
pdf_font = DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
pdf_page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):pdf_font})})
pdf_stream = DecodedStreamObject()
pdf_stream.set_data(b'BT /F1 12 Tf 15 60 Td (Receipt amount 29) Tj ET')
pdf_page[NameObject('/Contents')] = pdf_writer._add_object(pdf_stream)
pdf_buffer = BytesIO()
pdf_writer.write(pdf_buffer)
pdf_probe = extract_document_text(pdf_buffer.getvalue(), 'application/pdf', 'receipt.pdf')
assert pdf_probe['extraction_status'] == 'extracted' and 'Receipt amount 29' in pdf_probe['content_text']
result['pdf_evidence_worker'] = True
assert result["host_uid"] == 0
result["confinement_sha256"] = sha256(
    Path(confinement.__file__).read_bytes()
).hexdigest()

plugin_code = """
import ctypes, importlib, os, socket, subprocess
from worldengine_sdk import Plugin, PluginError
def denied(call):
    try: call()
    except (OSError, ImportError): return True
    return False
assert os.getuid() == os.getgid() == 65534
assert denied(lambda: importlib.import_module('lifeworld'))
assert denied(lambda: open('/proc/self/environ').read())
assert denied(socket.socket)
ROW = {'type':'object','properties':{'quantity':{'type':'integer'}},'required':['quantity'],'additionalProperties':False}
def create():
    p = Plugin().record('stock', ROW)
    @p.initialize()
    def opening(ctx):
        with ctx.transaction() as tx:
            tx.records.insert('stock','paper',{'quantity':2})
            return tx.finish()
    @p.command('stock.use')
    def use(ctx, request):
        with ctx.transaction() as tx:
            row = tx.records.get('stock','paper')
            tx.records.update('stock','paper',{'quantity':row.data['quantity']-1},expected_revision=row.revision)
            receipt = ctx.files.put('receipt.txt', b'Receipt')
            if request.payload.get('decline'): raise PluginError('declined','Cannot accept')
            return tx.finish({'receipt':receipt,'actor':ctx.actor_id})
    @p.query('stock.read')
    def read(ctx, request): return ctx.records.get('stock','paper').data
    @p.query('probe')
    def probe(ctx, request):
        libc = ctypes.CDLL(None, use_errno=True)
        return {
            'worker_uid':os.getuid(), 'worker_gid':os.getgid(),
            'host_file_denied':denied(lambda: open(request.payload['secret']).read()),
            'environment_hidden':'LIFEWORLD_ISOLATION_PROBE_SECRET' not in os.environ,
            'fork_denied':denied(os.fork),
            'exec_denied':denied(lambda: subprocess.run(['/bin/sh','-c','true'])),
            'network_denied':libc.socket(2,1,0) == -1,
            'ptrace_denied':libc.ptrace(16,request.payload['host_pid'],0,0) == -1,
            'mount_denied':libc.mount(b'proc',b'/proc',b'proc',0,0) == -1,
            'package_write_denied':denied(lambda: open('/package/injected.py','w')),
        }
    return p
"""

with tempfile.TemporaryDirectory(prefix="lifeworld-package-probe-") as temporary:
    root = Path(temporary)
    secret = root / "host-secret"
    secret.write_text("diagnostic-only")
    os.environ["LIFEWORLD_ISOLATION_PROBE_SECRET"] = "diagnostic-only"
    package = root / "source"
    (package / "src").mkdir(parents=True)
    (package / "src/example.py").write_text(plugin_code)
    world = World(seed=3)
    world.ctx.documents = ScopedDocumentStore(root / "files")
    runtime = install_plugin(
        world, load_plugin(package, "example:create"), package_id="probe"
    )
    boundary = runtime.query("probe", {"secret": str(secret), "host_pid": os.getpid()})
    assert boundary.pop("worker_uid") == boundary.pop("worker_gid") == 65534
    assert all(boundary.values()), boundary
    before = world.snapshot()
    try:
        runtime.command("stock.use", {"decline": True}, actor_id="customer")
    except PluginError as error:
        assert error.code == "declined"
    else:
        raise AssertionError("Expected business rejection")
    assert world.snapshot() == before
    issued = runtime.command("stock.use", {}, actor_id="customer")
    assert issued["actor"] == "customer"
    assert (
        world.ctx.documents.read(
            issued["receipt"]["document_id"], owner_id="customer", app_id="probe"
        )
        == b"Receipt"
    )
    assert runtime.query("stock.read", {}, actor_id="customer") == {"quantity": 1}
    assert world.kernel.status == "RUNNING"
    result.update(
        worker_uid=65534,
        worker_gid=65534,
        boundary=boundary,
        sdk_records_files_identity=True,
        atomic_business_rejection=True,
    )
    if profile == "build":
        from lifeworld.plugins.python_build import build_project
        from lifeworld.package_runtime.build import run_author_tests

        build = root / "build"
        source = build / "source"
        (source / "src/probe_sample").mkdir(parents=True)
        (source / "src/probe_sample/__init__.py").write_text("VALUE = 7\n")
        (source / "pyproject.toml").write_text(
            '[build-system]\nrequires=["setuptools>=65", "wheel"]\nbuild-backend="setuptools.build_meta"\n'
            '[project]\nname="lifeworld-isolation-probe"\nversion="1.0.0"\n'
            '[tool.setuptools.packages.find]\nwhere=["src"]\n'
        )
        checks = (
            "import os, socket\nassert os.getuid() == os.getgid() == 65534\n"
            'try: socket.socket()\nexcept PermissionError: pass\nelse: raise AssertionError("network allowed")\n'
        )
        (source / "setup.py").write_text(
            checks + "\nfrom setuptools import setup\nsetup()\n"
        )
        (source / "tests").mkdir()
        (source / "tests/conftest.py").write_text(checks)
        (source / "tests/test_value.py").write_text(
            'from probe_sample import VALUE\ndef test_value(tmp_path):\n    assert VALUE == 7\n    (tmp_path / "asset").write_text("output")\n'
        )
        lock = build_project(source, build)
        assert lock["build_toolchain"]["installed_digest"]
        run_author_tests(source, build, datasets={})
        assert "1 passed" in (build / "tests.log").read_text()
        result.update(build_hook_and_tests_confined=True, build_scratch_write=True)
    assert secret.read_text() == "diagnostic-only"
print(json.dumps(result, sort_keys=True), flush=True)
