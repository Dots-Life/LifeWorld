"""Runtime package workers forked from the pre-imported template keep isolation."""

import os
import textwrap

import pytest

import lifeworld.package_runtime.source as runtime_source
from lifeworld.package_runtime.source import (
    IsolatedSource,
    PackageExecutionError,
    _TemplateWorker,
)


def _source(tmp_path, code):
    root = tmp_path / "package"
    root.mkdir()
    (root / "worldengine.json").write_text("{}")
    (root / "src").mkdir()
    (root / "src" / "example.py").write_text(textwrap.dedent(code))
    return root


@pytest.fixture
def handles(monkeypatch, request):
    if not runtime_source._template_enabled() and request.node.name != (
        "test_disabled_or_failed_template_falls_back_to_a_fresh_interpreter"
    ):
        pytest.skip("fork template disabled by LIFEWORLD_PACKAGE_FORK_TEMPLATE=0")
    seen = []
    original = runtime_source._ForkTemplate.spawn

    def spawn(self, root, fd):
        handle = original(self, root, fd)
        seen.append(handle)
        return handle

    monkeypatch.setattr(runtime_source._ForkTemplate, "spawn", spawn)
    return seen


def test_each_call_is_a_new_confined_process_without_carried_state(tmp_path, handles):
    marker = tmp_path / "count"
    root = _source(
        tmp_path,
        """
        import builtins
        from worldengine_sdk import Plugin

        # A value left by an earlier call would survive only if the process
        # (or its imported modules) were reused between invocations.
        builtins.CALLS = getattr(builtins, "CALLS", 0) + 1
        if builtins.CALLS != 1:
            raise RuntimeError("package state carried across invocations")

        def create():
            return Plugin()
        """,
    )
    isolated = IsolatedSource(root, "example:create")
    for _ in range(3):
        isolated.execute({"action": "describe"})
    assert len(handles) == 3 and all(isinstance(h, _TemplateWorker) for h in handles)
    pids = {h.pid for h in handles}
    assert len(pids) == 3 and os.getpid() not in pids
    del marker


def test_forked_worker_cannot_reach_host_files_network_processes_or_template(
    tmp_path, handles
):
    secret = tmp_path / "host-secret"
    secret.write_text("private")
    template_pid = (
        runtime_source._template._process.pid
        if runtime_source._template._process
        else None
    )
    root = _source(
        tmp_path,
        f"""
        import ctypes, importlib, os, socket, subprocess
        from worldengine_sdk import Plugin

        def denied(call):
            try:
                call()
            except (OSError, ImportError):
                return True
            return False

        assert os.getuid() == 65534 and os.getgid() == 65534
        assert denied(lambda: importlib.import_module("lifeworld"))
        assert denied(lambda: open({str(secret)!r}).read())
        assert denied(lambda: open("/proc/self/environ").read())
        assert denied(lambda: socket.socket())
        assert denied(os.fork)
        assert denied(lambda: subprocess.run(["/bin/sh", "-c", "true"]))
        assert "worker_zygote" not in __import__("sys").modules
        libc = ctypes.CDLL(None, use_errno=True)
        assert libc.socket(2, 1, 0) == -1
        assert libc.ptrace(16, os.getppid(), 0, 0) == -1

        def create():
            return Plugin()
        """,
    )
    IsolatedSource(root, "example:create").execute({"action": "describe"})
    assert handles and isinstance(handles[-1], _TemplateWorker)
    assert secret.read_text() == "private"
    del template_pid


def test_forked_worker_exit_status_and_timeout_are_reported(tmp_path, handles):
    (tmp_path / "a").mkdir()
    crashing = _source(tmp_path / "a", "import os\nos._exit(23)\n")
    with pytest.raises(PackageExecutionError, match=r"worker exited with status 23"):
        IsolatedSource(crashing, "example:create").execute({"action": "describe"})
    (tmp_path / "b").mkdir()
    spinning = _source(tmp_path / "b", "while True:\n    pass\n")
    with pytest.raises((PackageExecutionError, TimeoutError)):
        IsolatedSource(spinning, "example:create").execute(
            {"action": "describe"}, timeout=1
        )
    assert len(handles) == 2 and all(isinstance(h, _TemplateWorker) for h in handles)
    # The spinning worker was killed, not left running.
    assert handles[-1].returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(handles[-1].pid, 0)


def test_disabled_or_failed_template_falls_back_to_a_fresh_interpreter(
    tmp_path, monkeypatch, handles
):
    root = _source(
        tmp_path,
        "from worldengine_sdk import Plugin\ndef create():\n    return Plugin()\n",
    )
    monkeypatch.setenv("LIFEWORLD_PACKAGE_FORK_TEMPLATE", "0")
    IsolatedSource(root, "example:create").execute({"action": "describe"})
    assert not handles
    monkeypatch.delenv("LIFEWORLD_PACKAGE_FORK_TEMPLATE")
    monkeypatch.setattr(runtime_source._ForkTemplate, "spawn", lambda *a: None)
    assert IsolatedSource(root, "example:create").execute({"action": "describe"})
