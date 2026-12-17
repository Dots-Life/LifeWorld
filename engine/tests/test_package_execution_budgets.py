"""Real workers keep their own execution budget across bounded SDK waits."""

import time

import pytest

from lifeworld.package_runtime import source as runtime_source
from lifeworld.package_runtime.source import IsolatedSource, PackageExecutionError


def worker(tmp_path, body):
    root = tmp_path / "package"
    (root / "src").mkdir(parents=True)
    (root / "src/budget.py").write_text(
        "from worldengine_sdk import Plugin\n"
        "import time\n"
        "def create():\n"
        "    plugin = Plugin()\n"
        "    @plugin.query('check')\n"
        "    def check(ctx, request):\n"
        + "\n".join("        " + line for line in body.splitlines())
        + "\n    return plugin\n"
    )
    source = IsolatedSource(root, "budget:create")
    contract = source.execute({"action": "describe"})
    request = dict(action="invoke", contract=contract, table="queries", handler="check", context={}, value={})
    return source, request


def test_sdk_waits_do_not_use_the_callers_execution_allowance(tmp_path):
    source, request = worker(tmp_path, "for _ in range(3):\n    ctx.query('bounded')\nreturn {'ok': True}")
    calls = []

    def dispatch(method, args, kwargs):
        assert (method, args, kwargs) == ("ctx.query", ["bounded"], {})
        calls.append(method)
        time.sleep(0.4)

    assert source.execute(request, dispatch, timeout=0.7) == {"ok": True}
    assert len(calls) == 3


def test_sdk_return_does_not_reset_spent_execution_time(tmp_path):
    source, request = worker(tmp_path,
        "for _ in range(4):\n"
        "    until = time.monotonic() + 0.25\n"
        "    while time.monotonic() < until:\n"
        "        pass\n"
        "    ctx.query('bounded')\n"
        "return {'ok': True}")
    calls = []

    def dispatch(method, args, kwargs):
        calls.append(method)
        time.sleep(0.1)

    with pytest.raises(PackageExecutionError):
        source.execute(request, dispatch, timeout=0.7)
    assert 1 <= len(calls) < 4


def test_repeated_host_calls_have_a_total_wall_limit(tmp_path, monkeypatch):
    source, request = worker(tmp_path, "for _ in range(100):\n    ctx.query('bounded')\nreturn {'ok': True}")
    monkeypatch.setattr(runtime_source, "HOST_DISPATCH_BUDGET_SEC", 0.2)
    calls = []

    def dispatch(method, args, kwargs):
        calls.append(method)
        time.sleep(0.4)

    with pytest.raises(PackageExecutionError, match="time budget exhausted"):
        source.execute(request, dispatch, timeout=0.7)
    assert 1 <= len(calls) <= 3
