"""Create immutable per-source filesystems and supervise fresh interpreters."""

import array
import json
import os
from pathlib import Path
from hashlib import sha256
import signal
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import threading

from .protocol import ProtocolError, ProtocolLimitError, receive, send


HOST_DISPATCH_BUDGET_SEC = 120


class PackageExecutionError(RuntimeError):
    """Untrusted code failed; it is never a successful business rejection."""

    def __init__(self, message, *, code="package_execution_failed", traceback_text=""):
        super().__init__(message)
        self.code = code
        self.traceback_text = traceback_text


class IsolationUnavailable(RuntimeError):
    """The trusted execution environment could not enforce its boundary."""


def _worker_exit_description(process):
    """Describe a closed worker channel with its native exit status."""
    if process is None:
        return "worker was not started"
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        return "worker is still running"
    code = process.poll()
    if code is None:
        return "worker exit status is unavailable"
    if code < 0:
        return f"worker terminated by {signal.strsignal(-code) or f'signal {-code}'}"
    return f"worker exited with status {code}"


def _copy_file(source, target):
    shutil.copyfile(source, target, follow_symlinks=True)
    os.chmod(target, 0o444)
    return str(target)


def _copy_tree(source, target):
    # Symlinks in author content must not smuggle host paths into a package.
    if source.is_symlink():
        raise ValueError(f"Package runtime sources cannot contain symlinks: {source}")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Package runtime sources cannot contain symlinks: {path}")
    shutil.copytree(
        source,
        target,
        copy_function=_copy_file,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    for path in [target, *target.rglob("*")]:
        if path.is_dir():
            path.chmod(0o555)


_base_lock = threading.Lock()
_base_directory = None


def _base():
    # lru_cache can run concurrent cold calls more than once. A losing
    # TemporaryDirectory then disappears as soon as its .name is read.
    # Publish exactly one owner and keep it alive for the process lifetime.
    global _base_directory
    with _base_lock:
        if _base_directory is None:
            _base_directory = _create_base()
        return _base_directory


def _create_base():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise IsolationUnavailable(
            "Package isolation requires Linux with chroot and privilege-drop capabilities"
        )
    temporary = tempfile.TemporaryDirectory(prefix="lifeworld-package-base-")
    root = Path(temporary.name)
    stdlib = Path(sysconfig.get_path("stdlib"))
    shutil.copytree(
        stdlib,
        root / "stdlib",
        copy_function=_copy_file,
        ignore=shutil.ignore_patterns(
            "site-packages",
            "__pycache__",
            "*.pyc",
            "test",
            "tests",
            "idlelib",
            "tkinter",
            "ensurepip",
        ),
    )
    from .native_libraries import native_libraries

    for filename, expected in native_libraries():
        path = Path(filename)
        target = root / path.relative_to("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_file(path, target)
        if sha256(target.read_bytes()).hexdigest() != expected:
            raise IsolationUnavailable(
                f"Native runtime library changed during setup: {filename}"
            )
    repository = Path(__file__).resolve().parents[2]
    _copy_tree(repository / "worldengine_sdk", root / "sdk/worldengine_sdk")
    (root / "runtime").mkdir()
    _copy_file(Path(__file__).with_name("protocol.py"), root / "runtime/protocol.py")
    _copy_file(
        Path(__file__).with_name("worker_app.py"), root / "runtime/worker_app.py"
    )
    _copy_file(
        Path(__file__).with_name("worker_renderer.py"),
        root / "runtime/worker_renderer.py",
    )
    _copy_file(
        Path(__file__).with_name("worker_template.py"),
        root / "runtime/worker_template.py",
    )
    _copy_file(
        Path(__file__).with_name("worker_build.py"), root / "runtime/worker_build.py"
    )
    import jinja2
    import markupsafe

    for module in (jinja2, markupsafe):
        _copy_tree(
            Path(module.__file__).parent, root / "dependencies" / module.__name__
        )
    _copy_tree(repository / "lifeworld/gui/templates", root / "templates")
    _copy_tree(repository / "lifeworld/gui/components", root / "components")
    shutil.copytree(
        "/usr/share/zoneinfo", root / "usr/share/zoneinfo", copy_function=_copy_file
    )
    for path in root.rglob("*"):
        if path.is_dir():
            path.chmod(0o555)
    return temporary


class _TemplateWorker:
    """Popen-shaped handle for a worker forked by the template process."""

    def __init__(self, status):
        self._status = status
        self.returncode = None
        status.settimeout(10)
        self.pid = receive(status)["pid"]

    def poll(self):
        if self.returncode is None:
            self._read(blocking=False)
        return self.returncode

    def _read(self, *, blocking, timeout=None):
        self._status.settimeout(timeout if blocking else 0)
        try:
            self.returncode = receive(self._status)["status"]
        except (BlockingIOError, TimeoutError):
            return
        except (OSError, EOFError, ProtocolError):
            # The reaper is gone without a report; the worker cannot outlive it
            # unnoticed because kill() targets its own session.
            self.returncode = -signal.SIGKILL

    def wait(self, timeout=None):
        if self.returncode is None:
            self._read(blocking=True, timeout=timeout)
            if self.returncode is None:
                raise subprocess.TimeoutExpired("package worker", timeout)
        return self.returncode

    def kill(self):
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def close(self):
        self._status.close()


class _ForkTemplate:
    """One pre-imported template per Engine process; restarted on failure."""

    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self._control = None

    def _start(self):
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self._process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(Path(__file__).with_name("worker_zygote.py")),
                    str(child.fileno()),
                ],
                pass_fds=(child.fileno(),),
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={"LANG": "C.UTF-8", "PYTHONHASHSEED": "0"},
                start_new_session=True,
            )
        finally:
            child.close()
        self._control = parent

    def spawn(self, root, worker_fd):
        """Return a worker handle, or None when the template is unavailable."""
        status_parent, status_child = socket.socketpair()
        try:
            with self._lock:
                for attempt in range(2):
                    if self._process is None or self._process.poll() is not None:
                        self._start()
                    try:
                        self._control.sendmsg(
                            [json.dumps({"root": str(root), "profile": "runtime"}).encode()],
                            [
                                (
                                    socket.SOL_SOCKET,
                                    socket.SCM_RIGHTS,
                                    array.array(
                                        "i", [worker_fd, status_child.fileno()]
                                    ),
                                )
                            ],
                        )
                        break
                    except OSError:
                        self._process = None
                        if attempt:
                            return None
            status_child.close()
            return _TemplateWorker(status_parent)
        except (OSError, EOFError, ProtocolError, KeyError, TypeError):
            status_parent.close()
            return None
        finally:
            status_child.close()


_template = _ForkTemplate()


def _template_enabled():
    return os.environ.get("LIFEWORLD_PACKAGE_FORK_TEMPLATE", "1") != "0"


class IsolatedRuntime:
    """Execution filesystem for pure templates or package Python code."""

    execution_profile = "runtime"

    def check_limits(self):
        """Build workspaces override this to monitor aggregate scratch usage."""

    def __init__(self, *, client_root=None):
        self.temporary = tempfile.TemporaryDirectory(prefix="lifeworld-package-source-")
        self.root = Path(self.temporary.name) / "jail"
        self.base = _base()
        shutil.copytree(Path(self.base.name), self.root, copy_function=os.link)
        if client_root is not None:
            _copy_tree(Path(client_root), self.root / "client")
        self.root.chmod(0o555)

    def execute(self, request, dispatch=None, *, timeout=15):
        from worldengine_sdk import PluginError
        from worldengine_sdk.app_contracts import CapabilityDenied
        from lifeworld.core.identifiers import new_identifier
        from lifeworld.kernel import CommandRejected

        parent, child = socket.socketpair()
        deadline = time.monotonic() + timeout
        total_deadline = deadline + (
            HOST_DISPATCH_BUDGET_SEC if dispatch is not None else 0
        )

        def remaining():
            seconds = min(deadline, total_deadline) - time.monotonic()
            if seconds <= 0:
                raise TimeoutError("Package execution time budget exhausted")
            return seconds

        process = None
        dispatching = False
        monitor = None
        stopped = threading.Event()
        violations = []
        transport_phase = "initial_request"
        try:
            # Runtime calls fork from a pre-imported template (a new confined
            # process per call, ~2 ms instead of ~100 ms interpreter startup);
            # builds and an unavailable template use a fresh interpreter.
            if self.execution_profile == "runtime" and _template_enabled():
                process = _template.spawn(self.root, child.fileno())
            if process is None:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-S",
                        str(Path(__file__).with_name("worker.py")),
                        str(self.root),
                        str(child.fileno()),
                        self.execution_profile,
                    ],
                    pass_fds=(child.fileno(),),
                    close_fds=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={"LANG": "C.UTF-8", "PYTHONHASHSEED": "0"},
                    start_new_session=True,
                )
            if self.execution_profile == "build":

                def watch():
                    while not stopped.wait(0.05):
                        try:
                            self.check_limits()
                        except Exception as exc:
                            violations.append(exc)
                            process.kill()
                            return

                monitor = threading.Thread(target=watch, daemon=True)
                monitor.start()
            child.close()
            parent.settimeout(remaining())
            # Construction and opening calls have a host-owned identifier scope.
            # Give this fresh interpreter its own child scope. No host state or
            # callable is exposed, and ordinary invocations still use fresh IDs.
            send(
                parent,
                {**request, "identifier_namespace": new_identifier()},
                deadline=time.monotonic() + remaining(),
            )
            for _ in range(10000):
                parent.settimeout(remaining())
                transport_phase = "worker_response"
                message = receive(parent, deadline=time.monotonic() + remaining())
                remaining()
                if type(message) is not dict:
                    raise ProtocolError("Worker response must be an object")
                kind = message.get("kind")
                if kind == "result" and set(message) == {"kind", "value"}:
                    self.check_limits()
                    if violations:
                        raise violations[0]
                    return message["value"]
                if kind == "setup_error" and set(message) == {"kind", "message"}:
                    raise IsolationUnavailable(message["message"])
                if kind == "error" and set(message) == {"kind", "error"}:
                    error = message["error"]
                    if error["business"]:
                        raise PluginError(**error["value"])
                    raise PackageExecutionError(
                        error["message"],
                        code=(
                            "package_transport_limit"
                            if error.get("code") == "package_transport_limit"
                            else "package_execution_failed"
                        ),
                        traceback_text=error["traceback"],
                    )
                if (
                    kind != "call"
                    or set(message) != {"kind", "method", "args", "kwargs"}
                    or dispatch is None
                ):
                    raise ProtocolError("Worker sent an unauthorized protocol message")
                dispatch_started = time.monotonic()
                try:
                    dispatching = True
                    value = dispatch(
                        message["method"], message["args"], message["kwargs"]
                    )
                    response = {"kind": "return", "value": value}
                except CapabilityDenied as exc:
                    response = {"kind": "denied", "message": str(exc)}
                except (PluginError, CommandRejected) as exc:
                    error = (
                        exc.as_dict()
                        if isinstance(exc, PluginError)
                        else PluginError(
                            exc.code, str(exc), retryable=exc.retryable
                        ).as_dict()
                    )
                    response = {"kind": "rejected", "error": error}
                finally:
                    # The child is blocked on its private SDK channel while
                    # the host calls other bounded components. Charge that
                    # wait to the total invocation limit, not its execution
                    # allowance. Repeated RPCs never reset either budget.
                    deadline += time.monotonic() - dispatch_started
                dispatching = False
                parent.settimeout(remaining())
                transport_phase = "sdk_return:" + str(message["method"])[:120]
                send(parent, response, deadline=time.monotonic() + remaining())
            raise ProtocolError("Package exceeded its SDK call limit")
        except (
            OSError,
            EOFError,
            ProtocolError,
            ValueError,
            KeyError,
            TypeError,
            RecursionError,
        ) as exc:
            # PluginError is a ValueError, but represents an explicit rejection.
            if isinstance(exc, PluginError) or dispatching:
                raise
            if process is None:
                raise IsolationUnavailable(str(exc)) from exc
            if violations:
                raise PackageExecutionError(
                    str(violations[0]), code="package_workspace_limit"
                ) from exc
            if isinstance(exc, ProtocolError):
                raise PackageExecutionError(
                    f"{exc} (phase={transport_phase}; {_worker_exit_description(process)})",
                    code=(
                        "package_transport_limit"
                        if isinstance(exc, ProtocolLimitError)
                        else "package_worker_failure"
                    ),
                ) from exc
            raise PackageExecutionError(
                f"{exc} ({_worker_exit_description(process)})",
                code="package_worker_failure",
            ) from exc
        finally:
            parent.close()
            child.close()
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                if isinstance(process, _TemplateWorker):
                    process.close()
            stopped.set()
            if monitor is not None:
                monitor.join()


class IsolatedSource(IsolatedRuntime):
    def __init__(self, source_root, entrypoint, *, client_root=None):
        super().__init__(client_root=client_root)
        self.entrypoint = entrypoint
        root = Path(source_root).resolve()
        from lifeworld.plugins.packaging import python_runtime_root, directory_digest

        source = python_runtime_root(root)
        self.source_digest = directory_digest(source)
        _copy_tree(source, self.root / "package")
        if directory_digest(self.root / "package") != self.source_digest:
            raise ValueError("Package source changed while preparing isolation")

    def execute(self, request, dispatch=None, *, timeout=15):
        return super().execute(
            {**request, "entrypoint": self.entrypoint}, dispatch, timeout=timeout
        )
