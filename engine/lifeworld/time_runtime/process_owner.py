"""Own and reap one complete native process tree before releasing its resources.

This runs in a dedicated, single-threaded host process. Linux subreaper adoption
also covers double forks and descendants that change process group or session;
waiting for only the original UML PID cannot establish that RAM is unused.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import signal
import time


WAIT_ALL = 0x40000000  # __WALL: UML also creates clone children.
SHUTDOWN_SECONDS = 30


def _prctl(option, value):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "native process ownership unavailable")


def _children(proc=Path("/proc")):
    # CONFIG_PROC_CHILDREN is absent in the Nex carrier kernel. PPid/status is
    # the required ownership surface; do not depend on the optional children
    # file or assume process groups contain all UML address-space processes.
    def status(path):
        return dict(line.split(":", 1) for line in path.read_text().splitlines())

    parent = status(proc / "self/status")
    namespace_pids = [int(pid) for pid in parent["NSpid"].split()]
    if namespace_pids[-1] != os.getpid():
        raise RuntimeError("native owner cannot identify its procfs PID namespace")
    namespace_index = len(namespace_pids) - 1
    result = []
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            child = status(entry / "status")
        except (FileNotFoundError, ProcessLookupError):
            continue
        if int(child["PPid"]) == int(parent["Pid"]):
            # procfs can be mounted from an ancestor namespace. Use the PID
            # visible to kill() here, including children in deeper namespaces.
            result.append(int(child["NSpid"].split()[namespace_index]))
    return result


def _kill_children():
    # These PIDs are our own unreaped children, never a global process-name
    # match. This process is single-threaded, SIGCHLD is blocked, and nothing
    # can reap them between this read and kill, so their PIDs cannot be reused.
    for pid in _children():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def supervise(argv, receipt, parent_pid):
    watched = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGCHLD}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    _prctl(36, 1)  # PR_SET_CHILD_SUBREAPER
    _prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    # Publish only after stop signals are blocked and ownership is installed.
    # The provider can now request close even before the payload is forked.
    receipt.with_suffix(".ready").write_text(str(os.getpid()) + "\n")
    started = time.monotonic()
    result = {
        "complete": False,
        "leader_pid": None,
        "leader_returncode": None,
        "reaped_descendants": 0,
        "stop_reason": None,
        "remaining_children": [],
    }
    try:
        # The parent can die between creating us and installing PDEATHSIG.
        if os.getppid() != parent_pid:
            result.update(complete=True, stop_reason="owner_parent_exited")
            return 125
        leader = os.fork()
        if leader == 0:
            try:
                os.setsid()
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                os.execvp(argv[0], argv)
            except BaseException as error:
                os.write(2, f"native child exec failed: {error}\n".encode())
                os._exit(127)
        result["leader_pid"] = leader
        deadline = None
        while True:
            # Reparenting happens before waitpid reports the dying parent.
            # ECHILD is therefore the barrier for the *whole* adopted tree.
            try:
                while True:
                    pid, status = os.waitpid(-1, os.WNOHANG | WAIT_ALL)
                    if pid == 0:
                        break
                    if pid == leader:
                        result["leader_returncode"] = os.waitstatus_to_exitcode(status)
                        if deadline is None:
                            result["stop_reason"] = "leader_exited"
                            deadline = time.monotonic() + SHUTDOWN_SECONDS
                    else:
                        result["reaped_descendants"] += 1
            except ChildProcessError:
                result["complete"] = True
                code = result["leader_returncode"]
                return code if code is not None and code >= 0 else 128 - (code or 0)
            if deadline is not None:
                _kill_children()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("native process tree did not finish releasing resources")
                received = signal.sigtimedwait(watched, remaining)
                if received is None:
                    raise TimeoutError("native process tree did not finish releasing resources")
            else:
                received = signal.sigwaitinfo(watched)
            if received.si_signo != signal.SIGCHLD and deadline is None:
                result["stop_reason"] = signal.Signals(received.si_signo).name
                deadline = time.monotonic() + SHUTDOWN_SECONDS
    except BaseException as error:
        result["error"] = f"{type(error).__name__}: {error}"
        try:
            result["remaining_children"] = _children()
            _kill_children()
        except Exception as cleanup_error:
            result["ownership_error"] = f"{type(cleanup_error).__name__}: {cleanup_error}"
        raise
    finally:
        result["host_elapsed_seconds"] = time.monotonic() - started
        temporary = receipt.with_suffix(".tmp")
        with temporary.open("x") as stream:
            json.dump(result, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.command or args.command[0] != "--" or len(args.command) < 2:
        parser.error("requires -- followed by the native executable and arguments")
    raise SystemExit(supervise(args.command[1:], args.receipt, args.parent_pid))


if __name__ == "__main__":
    main()
