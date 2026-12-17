"""Pre-imported fork template for runtime package workers. Trusted code only.

Started once per Engine process exactly like a fresh worker (``-I -S``, empty
environment, no stdio). It imports the worker bootstrap and the SDK's stdlib
dependencies, then serves one request per control message: the host passes a
private worker channel and a per-call status channel (SCM_RIGHTS) plus the
jail root. It never receives request content and never runs package code.

For each request the template forks a reaper; the reaper forks the worker and
reports its pid and native exit status on the status channel. The worker is a
new process per invocation and runs the unchanged ``worker.main()``, so
confinement (chroot, privilege drop, seccomp, rlimits) still precedes every
package import. The template stays single-threaded, so fork is safe here.
"""

import array
import json
import os
import select
import socket
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import worker
from protocol import send

# Warm the modules every worker imports before running package code.
sys.path.insert(0, str(HERE.parents[1]))
import worldengine_sdk
import worldengine_sdk._identifiers
import worldengine_sdk.app_contracts  # noqa: F401

sys.path[:] = [p for p in sys.path if p not in (str(HERE.parents[1]),)]

MAX_REQUEST = 4096


def _status(code):
    if os.WIFSIGNALED(code):
        return -os.WTERMSIG(code)
    return os.WEXITSTATUS(code)


def _serve(control, root, profile, worker_fd, status_fd):
    pid = os.fork()
    if pid == 0:
        # Worker: same argv and session semantics as a fresh interpreter.
        try:
            control.close()
            os.close(status_fd)
            os.setsid()
            sys.argv = [str(HERE / "worker.py"), root, str(worker_fd), profile]
            worker.main()
        finally:
            os._exit(0)
    os.close(worker_fd)
    status = socket.socket(fileno=status_fd)
    try:
        send(status, {"pid": pid})
        _, code = os.waitpid(pid, 0)
        send(status, {"status": _status(code)})
    except OSError:
        pass
    finally:
        status.close()


def main():
    control = socket.socket(fileno=int(sys.argv[1]))
    while True:
        while True:
            try:
                reaped, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if reaped == 0:
                break
        readable, _, _ = select.select([control], [], [], 1.0)
        if not readable:
            continue
        fds = array.array("i")
        message, ancillary, _, _ = control.recvmsg(
            MAX_REQUEST, socket.CMSG_LEN(2 * fds.itemsize)
        )
        if not message:
            return
        for level, kind, data in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                fds.frombytes(data[: len(data) - len(data) % fds.itemsize])
        request = json.loads(message)
        if len(fds) != 2 or request.get("profile") != "runtime":
            for fd in fds:
                os.close(fd)
            continue
        worker_fd, status_fd = fds
        if os.fork() == 0:
            # Reaper: owns this one worker's lifetime and exit report.
            try:
                _serve(control, request["root"], request["profile"], worker_fd, status_fd)
            finally:
                os._exit(0)
        os.close(worker_fd)
        os.close(status_fd)


if __name__ == "__main__":
    main()
