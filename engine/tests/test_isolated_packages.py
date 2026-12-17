"""Exercise the real OS boundary, including native code and formal SDK calls."""

from copy import deepcopy
import inspect
from pathlib import Path
import textwrap

import pytest

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.kernel.component_faults import ComponentUnavailable
from lifeworld.package_runtime.confinement import CPU_LIMIT_SECONDS
from lifeworld.package_runtime.plugin import load_plugin
from lifeworld.package_runtime.protocol import MAX_FRAME, ProtocolLimitError
from lifeworld.package_runtime.source import (
    IsolatedRuntime,
    IsolatedSource,
    PackageExecutionError,
)
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError


def source(tmp_path, code):
    root = tmp_path / "source"
    (root / "src").mkdir(parents=True)
    (root / "src/example.py").write_text(textwrap.dedent(code))
    return root


@pytest.fixture
def stock_source(tmp_path):
    return source(
        tmp_path,
        """
        from worldengine_sdk import Plugin, PluginError
        import os

        ROW = {"type":"object", "properties":{"quantity":{"type":"integer"}}, "required":["quantity"], "additionalProperties":False}

        def create():
            p = Plugin().record("stock", ROW)

            @p.initialize()
            def opening(ctx):
                with ctx.transaction() as tx:
                    tx.records.insert("stock", "paper", {"quantity": 2})
                    return tx.finish()

            @p.command("stock.use")
            def use(ctx, request):
                with ctx.transaction() as tx:
                    row = tx.records.get("stock", "paper")
                    tx.records.update("stock", "paper", {"quantity":row.data["quantity"]-1}, expected_revision=row.revision)
                    receipt = ctx.files.put("receipt.txt", b"Receipt")
                    tx.schedule(key="reminder", at_sec=10, handler="reminder")
                    if request.payload.get("decline"):
                        raise PluginError("declined", "无法受理")
                    if request.payload.get("crash"):
                        os._exit(23)
                    return tx.finish({"receipt":receipt, "actor":ctx.actor_id})

            @p.on_timer("reminder")
            def reminder(ctx, timer):
                raise RuntimeError("broken reminder")

            @p.query("stock.read")
            def read(ctx, request):
                return ctx.records.get("stock", "paper").data

            return p
    """,
    )


def stock_world(root, tmp_path):
    world = World(seed=3)
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    runtime = install_plugin(
        world,
        load_plugin(root, "example:create"),
        package_id="stock",
    )
    return world, runtime


def test_real_worker_preserves_sdk_records_files_identity_and_atomic_rejection(
    stock_source, tmp_path
):
    world, runtime = stock_world(stock_source, tmp_path)
    before = world.snapshot()
    with pytest.raises(PluginError, match="无法受理"):
        runtime.command("stock.use", {"decline": True}, actor_id="customer")
    assert world.snapshot() == before
    result = runtime.command("stock.use", {}, actor_id="customer")
    assert result["actor"] == "customer"
    assert (
        world.ctx.documents.read(
            result["receipt"]["document_id"], owner_id="customer", app_id="stock"
        )
        == b"Receipt"
    )
    assert runtime.query("stock.read", {}, actor_id="customer") == {"quantity": 1}
    assert world.kernel.status == "RUNNING"


def test_worker_exit_rolls_back_only_its_attempt_and_failure_survives_restore(
    stock_source, tmp_path
):
    world, runtime = stock_world(stock_source, tmp_path)
    state = deepcopy(runtime.state)
    files = world.ctx.documents.snapshot()
    with pytest.raises(ComponentUnavailable):
        runtime.command("stock.use", {"crash": True}, actor_id="customer")
    assert runtime.state == state
    assert world.ctx.documents.snapshot() == files
    assert world.kernel.status == "RUNNING"
    other = Plugin()

    @other.command("ping")
    def ping(ctx, request):
        return {"ok": True}

    independent = install_plugin(world, other, package_id="other")
    assert independent.command("ping", {}) == {"ok": True}
    saved = world.snapshot()
    recovered_world, recovered = stock_world(stock_source, tmp_path / "recovered")
    install_plugin(recovered_world, other, package_id="other")
    recovered_world.restore(saved)
    assert recovered.failure == runtime.failure
    with pytest.raises(ComponentUnavailable):
        recovered.query("stock.read", {})
    with pytest.raises(ValueError, match="current service incident"):
        recovered.retry_failed_execution("wrong")
    recovered.retry_failed_execution(recovered.failure["incident_id"])
    assert (
        recovered.command("stock.use", {}, actor_id="customer")["actor"] == "customer"
    )
    assert recovered_world.kernel.status == "RUNNING"


def test_worker_exit_diagnostic_includes_native_status(tmp_path):
    root = source(
        tmp_path,
        """
        import os
        os._exit(23)
        """,
    )
    isolated = IsolatedSource(root, "example:create")

    with pytest.raises(
        PackageExecutionError,
        match=r"closed its channel \(worker exited with status 23\)",
    ):
        isolated.execute({"action": "describe"})


def test_large_sdk_request_return_and_result_cross_real_isolation(tmp_path):
    root = source(
        tmp_path,
        """
        from worldengine_sdk import Plugin
        def create():
            plugin = Plugin()
            @plugin.query("echo")
            def echo(ctx, request):
                return ctx.query("echo", request)
            return plugin
        """,
    )
    isolated = IsolatedSource(root, "example:create")
    contract = isolated.execute({"action": "describe"})
    value = {"attachment": "x" * (MAX_FRAME + 1024)}
    calls = []

    def dispatch(method, args, kwargs):
        assert (method, args[0], kwargs) == ("ctx.query", "echo", {})
        calls.append(method)
        return args[1]

    assert (
        isolated.execute(
            {
                "action": "invoke",
                "contract": contract,
                "table": "queries",
                "handler": "echo",
                "value": value,
                "context": {},
            },
            dispatch,
        )
        == value
    )
    assert calls == ["ctx.query"]  # No replay of SDK business operations.


def test_sdk_return_limit_reports_phase_and_owned_error(tmp_path, monkeypatch):
    from lifeworld.package_runtime import source as runtime_source

    root = source(
        tmp_path,
        """
        from worldengine_sdk import Plugin
        def create():
            plugin = Plugin()
            @plugin.query("read")
            def read(ctx, request):
                return ctx.records.list("messages")
            return plugin
        """,
    )
    isolated = IsolatedSource(root, "example:create")
    contract = isolated.execute({"action": "describe"})
    original = runtime_source.send

    def limited(channel, value, **kwargs):
        if value.get("kind") == "return":
            raise ProtocolLimitError(1025, 1024)
        return original(channel, value, **kwargs)

    monkeypatch.setattr(runtime_source, "send", limited)
    with pytest.raises(
        PackageExecutionError, match="phase=sdk_return:records.list"
    ) as error:
        isolated.execute(
            {
                "action": "invoke",
                "contract": contract,
                "table": "queries",
                "handler": "read",
                "value": {},
                "context": {},
            },
            lambda *args: [],
        )
    assert error.value.code == "package_transport_limit"


def test_worker_transport_limit_keeps_its_classification(tmp_path):
    root = source(
        tmp_path,
        """
        from protocol import ProtocolLimitError
        def create():
            raise ProtocolLimitError(1025, 1024)
        """,
    )
    with pytest.raises(PackageExecutionError, match="bytes=1025, limit=1024") as error:
        IsolatedSource(root, "example:create").execute({"action": "describe"})
    assert error.value.code == "package_transport_limit"


def test_runtime_cpu_limit_is_not_stricter_than_default_wall_budget():
    default_timeout = (
        inspect.signature(IsolatedRuntime.execute).parameters["timeout"].default
    )
    assert CPU_LIMIT_SECONDS["runtime"] >= default_timeout


def test_failed_timer_keeps_pending_delivery_without_stopping_other_services(
    stock_source, tmp_path
):
    world, runtime = stock_world(stock_source, tmp_path)
    runtime.command("stock.use", {}, actor_id="customer")
    world.settle_until(10)
    assert runtime.failure is not None
    assert len(runtime.state["pending"]) == 1
    assert not runtime.state["processed"]
    assert world.kernel.status == "RUNNING"
    world.settle_until(50)
    assert len(runtime.state["pending"]) == 1


def test_factory_and_native_code_cannot_reach_host_files_network_or_processes(
    tmp_path, monkeypatch
):
    secret = tmp_path / "host-secret"
    secret.write_text("private")
    monkeypatch.setenv("LIFEWORLD_TEST_SECRET", "private")
    root = source(
        tmp_path,
        """
        from worldengine_sdk import Plugin
        import ctypes, importlib, os, socket, subprocess

        def denied(call):
            try:
                call()
            except (OSError, ImportError):
                return True
            return False

        # The factory itself executes after confinement, before any handler.
        assert os.getuid() == 65534
        assert denied(lambda: importlib.import_module("lifeworld"))
        assert denied(lambda: open("/proc/self/environ").read())
        assert denied(lambda: socket.socket())

        def create():
            p = Plugin()
            @p.query("probe")
            def probe(ctx, req):
                libc = ctypes.CDLL(None, use_errno=True)
                result = {
                    "file":denied(lambda: open(req.payload["secret"]).read()),
                    "environment":"LIFEWORLD_TEST_SECRET" not in os.environ,
                    "fork":denied(os.fork),
                    "exec":denied(lambda: subprocess.run(["/bin/sh", "-c", "true"])),
                    "native_network":libc.socket(2, 1, 0) == -1,
                    "native_ptrace":libc.ptrace(16, req.payload["host_pid"], 0, 0) == -1,
                    "native_mount":libc.mount(b"proc", b"/proc", b"proc", 0, 0) == -1,
                    "write":denied(lambda: open("/package/injected.py", "w")),
                }
                return result
            return p
    """,
    )
    import os

    runtime = install_plugin(
        World(), load_plugin(root, "example:create"), package_id="probe"
    )
    assert all(
        runtime.query(
            "probe", {"secret": str(secret), "host_pid": os.getpid()}
        ).values()
    )
    assert secret.read_text() == "private"


def test_context_tampering_cannot_replace_host_identity_or_call_private_methods(
    tmp_path,
):
    root = source(
        tmp_path,
        """
        from worldengine_sdk import Plugin, PluginError
        def create():
            p = Plugin()
            @p.command("probe")
            def probe(ctx, req):
                ctx.actor_id = "victim"
                with ctx.transaction() as tx:
                    try:
                        ctx._apply_changes([{"path":["records"],"operation":"set","value":{}}])
                    except PluginError as error:
                        denied = error.code
                    else:
                        raise RuntimeError("private call succeeded")
                    handle = ctx.files.put("mine.txt", b"Own file")
                    return tx.finish({"handle":handle,"denied":denied})
            return p
    """,
    )
    world = World()
    world.ctx.documents = ScopedDocumentStore(tmp_path / "files")
    runtime = install_plugin(
        world, load_plugin(root, "example:create"), package_id="probe"
    )
    result = runtime.command("probe", {}, actor_id="actual")
    assert result["denied"] == "sdk_operation_denied"
    assert (
        world.ctx.documents.read(
            result["handle"]["document_id"], owner_id="actual", app_id="probe"
        )
        == b"Own file"
    )
    with pytest.raises(PermissionError):
        world.ctx.documents.read(
            result["handle"]["document_id"], owner_id="victim", app_id="probe"
        )


def test_infinite_factory_is_terminated_with_bounded_wait(tmp_path):
    root = source(tmp_path, "def create():\n    while True: pass\n")
    isolated = IsolatedSource(root, "example:create")
    with pytest.raises(PackageExecutionError):
        isolated.execute({"action": "describe"}, timeout=0.3)


def test_author_symlink_cannot_mount_a_host_directory(tmp_path):
    root = source(tmp_path, "def create(): pass\n")
    (root / "src/host").symlink_to(Path("/"), target_is_directory=True)
    with pytest.raises(ValueError, match="symlinks"):
        IsolatedSource(root, "example:create")


def test_worker_shuffle_preserves_in_place_semantics_and_rejection_rng_rollback(
    tmp_path,
):
    root = source(
        tmp_path,
        """
        from worldengine_sdk import Plugin, PluginError
        def create():
            p = Plugin()
            @p.command("shuffle")
            def shuffle(ctx, req):
                with ctx.transaction() as tx:
                    values = list(range(30))
                    assert ctx.random.shuffle(values) is None
                    if req.payload.get("decline"):
                        raise PluginError("declined", "无法受理")
                    return tx.finish({"values": values})
            return p
    """,
    )
    world = World(seed=103)
    runtime = install_plugin(
        world, load_plugin(root, "example:create"), package_id="cards"
    )
    saved = world.snapshot()
    expected = runtime.command("shuffle", {})["values"]
    assert expected != list(range(30)) and sorted(expected) == list(range(30))
    world.restore(saved)
    with pytest.raises(PluginError):
        runtime.command("shuffle", {"decline": True})
    assert runtime.command("shuffle", {})["values"] == expected


def test_invalid_sdk_arguments_do_not_execute_or_allocate_in_the_host(tmp_path):
    root = source(
        tmp_path,
        """
        from worldengine_sdk import Plugin, PluginError
        def create():
            p = Plugin()
            @p.command("probe")
            def probe(ctx, req):
                with ctx.transaction() as tx:
                    bad_calls = [
                        lambda: ctx.random.choices([1], k=10**12),
                        lambda: ctx.random.getrandbits(10**12),
                        lambda: ctx.records.get([], "key"),
                        lambda: tx.records.update("stock", "one", []),
                        lambda: ctx.query([], {}),
                    ]
                    errors = []
                    for call in bad_calls:
                        try:
                            call()
                        except PluginError as error:
                            errors.append(error.code)
                    return tx.finish({"errors": errors, "sample": ctx.random.choice(seq=[7])})
            return p
    """,
    )
    world = World(seed=51)
    runtime = install_plugin(
        world, load_plugin(root, "example:create"), package_id="probe"
    )
    result = runtime.command("probe", {})
    assert result == {"errors": ["invalid_sdk_arguments"] * 5, "sample": 7}
    assert world.kernel.status == "RUNNING" and runtime.failure is None
