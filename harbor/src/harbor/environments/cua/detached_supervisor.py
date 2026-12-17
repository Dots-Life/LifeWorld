"""Trusted Linux supervisor staged in a private directory for one detached job.

Shutdown IPC only requests termination. The control supervisor validates live
ancestry; the persona helper pins and rechecks target PID birth and UID.
"""

SIGNAL_HELPER_SOURCE = r"""
import os
from pathlib import Path
import signal
import sys


def process(pid):
    try:
        row = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        uid = next(line.split()[1] for line in Path(f"/proc/{pid}/status").read_text().splitlines() if line.startswith("Uid:"))
        return {"ppid": int(row[1]), "birth": int(row[19]), "uid": int(uid)}
    except (FileNotFoundError, ProcessLookupError):
        return None


def belongs(pid, birth, uid, owner, owner_birth):
    original = process(pid)
    if original is None or original["birth"] != birth or original["uid"] != uid:
        return False
    seen = set()
    current = pid
    while current not in seen:
        seen.add(current)
        row = process(current)
        if row is None:
            return False
        if current == owner:
            return row["birth"] == owner_birth
        current = row["ppid"]
        if current <= 1:
            return False
    return False


def send(pid, birth, uid, owner, owner_birth, number):
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return "gone"
    try:
        if belongs(pid, birth, uid, owner, owner_birth):
            # Birth is rechecked after the ancestry walk; pidfd pins the target
            # even if it exits or its numeric PID is reused after this point.
            row = process(pid)
            if row and row["birth"] == birth and row["uid"] == uid:
                signal.pidfd_send_signal(fd, number)
                return "sent"
        return "mismatch"
    except ProcessLookupError:
        return "gone"
    finally:
        os.close(fd)


def send_target(pid, birth, uid, number):
    # The trusted control supervisor has already checked ancestry. The persona
    # cannot inspect that cross-UID chain under hidepid=2. Pin and recheck only
    # its own target here; PID reuse cannot change which process is signalled.
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return "gone"
    try:
        row = process(pid)
        if row and row["birth"] == birth and row["uid"] == uid:
            signal.pidfd_send_signal(fd, number)
            return "sent"
        return "gone" if row is None else "mismatch"
    except ProcessLookupError:
        return "gone"
    finally:
        os.close(fd)


if __name__ == "__main__":
    args = list(map(int, sys.argv[1:]))
    if len(args) != 4 or os.geteuid() != args[2] or args[2] == 0:
        raise RuntimeError("signal helper requires its non-root target UID")
    print(send_target(*args))
"""

SUPERVISOR_SOURCE = (
    "SIGNAL_HELPER_SOURCE = "
    + repr(SIGNAL_HELPER_SOURCE)
    + "\n"
    + r"""
import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

helper = {"__name__": "owned_signal_helper"}
exec(SIGNAL_HELPER_SOURCE, helper)
process = helper["process"]
root = Path(sys.argv[1])
mode = sys.argv[2]
status_file = root / "status.json"
stop_file = root / "cancel"
lock_file = root / "run.lock"
heartbeat_file = root / "heartbeat"
HEARTBEAT_TTL_SEC = 45.0


def status(value):
    temporary = root / ("status." + str(os.getpid()))
    temporary.write_text(json.dumps(value))
    os.replace(temporary, status_file)


def saved_status():
    try:
        return json.loads(status_file.read_text())
    except FileNotFoundError:
        return {}


def descendants(parent):
    # /proc/stat supplies PID birth and current PPID in one read. Unlike
    # /task/children, these records are readable across the sealed UID boundary.
    rows = {}
    for path in Path("/proc").iterdir():
        if path.name.isdigit():
            row = process(int(path.name))
            if row is not None:
                rows[int(path.name)] = row
    found = {}
    parents = {parent}
    while parents:
        next_parents = set()
        for pid, row in rows.items():
            if pid not in found and row["ppid"] in parents:
                found[pid] = row
                next_parents.add(pid)
        parents = next_parents
    return found


def signal_owned(pid, row, owner_birth, number):
    args = (pid, row["birth"], row["uid"], os.getpid(), owner_birth, number)
    try:
        return helper["send"](*args), ""
    except PermissionError:
        # Existing sudo policy only permits the persona. Root sudo monitors
        # must exit naturally after their persona child; never promote control.
        if row["uid"] == 0:
            return "denied", "root monitor is outside persona signalling rights"
        try:
            if not helper["belongs"](*args[:-1]):
                return "mismatch", "ancestry changed before persona delegation"
        except OSError as error:
            return "error", type(error).__name__ + ": " + str(error)
        target = (pid, row["birth"], row["uid"], int(number))
        try:
            result = subprocess.run(
                ["sudo", "-n", "-u", f"#{row['uid']}", "/usr/bin/python3", "-I", "-S", "-c",
                 SIGNAL_HELPER_SOURCE, *map(str, target)],
                cwd="/", capture_output=True, text=True, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            return "error", type(error).__name__ + ": " + str(error)
        receipt = result.stdout.strip()
        if result.returncode == 0 and receipt in {"sent", "gone", "mismatch"}:
            return receipt, ""
        return "error", "persona helper rc=" + str(result.returncode) + ": " + result.stderr[-1000:]
    except OSError as error:
        return "error", type(error).__name__ + ": " + str(error)


def attempt_signals(owned, owner_birth, number, signalled, retry_after, failures, now):
    for pid, row in reversed(tuple(owned.items())):
        key = (pid, row["birth"], number)
        if key in signalled or now < retry_after.get(key, 0):
            continue
        outcome, detail = signal_owned(pid, row, owner_birth, number)
        if outcome in {"sent", "gone"}:
            signalled.add(key)
            retry_after.pop(key, None)
            failures.pop(str(pid), None)
        else:
            # Keep the subreaper and ownership lock alive. A transient ancestry
            # change or failed helper is not a signal acknowledgement. Rate-limit
            # retries, retain the lease, and let bounded control RPCs report failure.
            retry_after[key] = time.monotonic() + 0.5
            failures[str(pid)] = {"birth": row["birth"], "signal": int(number),
                                  "outcome": outcome, "detail": detail}


if mode == "launch":
    # Start a separate session without shell background-job semantics. No CUA
    # request pipe (including stdin or an extra descriptor) reaches the daemon.
    subprocess.Popen(
        ["/usr/bin/python3", str(root / "supervisor.py"), str(root), "run", sys.argv[3]],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True)
    print("__LAUNCHED__")
    sys.exit(0)

lock = lock_file.open("a+")
if mode == "heartbeat":
    if saved_status().get("state") == "stopped":
        print("__STOPPED__")
        sys.exit(0)
    if stop_file.exists() or saved_status().get("state") == "failed":
        raise RuntimeError("supervisor is stopping or failed")
    temporary = root / ("heartbeat." + str(os.getpid()))
    temporary.write_text(str(time.monotonic()))
    os.replace(temporary, heartbeat_file)
    print("__ALIVE__")
    sys.exit(0)
if mode == "status":
    print("__STOPPED__" if saved_status().get("state") == "stopped" else "__RUNNING__")
    sys.exit(0)
if mode == "stop":
    stop_file.touch()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        saved = saved_status()
        if saved.get("state") == "stopped":
            print("__STOPPED__")
            sys.exit(0)
        if saved.get("state") == "failed":
            raise RuntimeError(saved.get("error", "supervisor failed"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            # Reload after locking: the supervisor may have exited while this
            # request waited. A lost running owner never proves its tree died.
            saved = saved_status()
            if saved.get("state") in {"running", "stopping", "failed"}:
                raise RuntimeError("supervisor disappeared before descendant exit acknowledgement")
            status({"state": "stopped", "reason": "cancelled before launch"})
            print("__STOPPED__")
            sys.exit(0)
        time.sleep(0.05)
    raise RuntimeError("owned descendants did not acknowledge shutdown")

try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(0)
if stop_file.exists() or status_file.exists():
    sys.exit(0)

launch_attempted = False
try:
    probe = os.pidfd_open(os.getpid())
    os.close(probe)
    if not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("Linux pidfd signalling is required")
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot enable child subreaper")
    interrupted = False
    def interrupted_signal(number, frame):
        global interrupted
        interrupted = True
    signal.signal(signal.SIGTERM, interrupted_signal)
    signal.signal(signal.SIGINT, interrupted_signal)
    owner_birth = process(os.getpid())["birth"]
    launched_at = time.monotonic()
    stopped_reason = "command exited"
    status({"state": "running", "supervisor_pid": os.getpid(),
            "start_time_ticks": owner_birth})
    with (root / "out").open("wb") as stdout, (root / "err").open("wb") as stderr:
        launch_attempted = True
        child = subprocess.Popen([sys.argv[3], str(root / "cmd.sh")],
            stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            start_new_session=True)
        return_code = None
        terminating_at = None
        signalled = set()
        retry_after = {}
        signal_failures = {}
        last_failure_status = 0.0
        while True:
            has_children = False
            while True:
                try:
                    pid, code = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if not pid:
                    has_children = True
                    break
                if pid == child.pid:
                    return_code = os.waitstatus_to_exitcode(code)
                    child.returncode = return_code
                    code = return_code if return_code >= 0 else 128 - return_code
                    (root / "rc").write_text(str(code) + "\n")
                    (root / "done").touch()
            try:
                last_heartbeat = float(heartbeat_file.read_text())
            except FileNotFoundError:
                last_heartbeat = launched_at
            heartbeat_expired = time.monotonic() - last_heartbeat > HEARTBEAT_TTL_SEC
            stopping = interrupted or stop_file.exists() or heartbeat_expired
            if stopping:
                stopped_reason = "heartbeat expired" if heartbeat_expired else "cancelled"
            if return_code is None and not stopping:
                # The subreaper already retains ownership. Model calls do not
                # need a full process-table scan while the main command lives.
                time.sleep(0.05)
                continue
            owned = descendants(os.getpid())
            if return_code is not None and not owned and not has_children:
                # ECHILD is the final proof. A restricted/incomplete /proc view
                # alone must never claim an invisible adopted child has exited.
                break
            # A successful command may intentionally launch a background
            # service. Retain ownership until cancellation or lease teardown.
            if stopping:
                if terminating_at is None:
                    terminating_at = time.monotonic()
                number = signal.SIGTERM if time.monotonic() - terminating_at < 1 else signal.SIGKILL
                now = time.monotonic()
                attempt_signals(owned, owner_birth, number, signalled, retry_after,
                                signal_failures, now)
                if signal_failures and now - last_failure_status >= 1:
                    status({"state": "stopping", "supervisor_pid": os.getpid(),
                            "start_time_ticks": owner_birth, "signal_failures": signal_failures})
                    last_failure_status = now
            time.sleep(0.05 if stopping else 1)
    code = return_code if return_code >= 0 else 128 - return_code
    status({"state": "stopped", "return_code": code, "reason": stopped_reason,
            "supervisor_pid": os.getpid(), "start_time_ticks": owner_birth})
except BaseException as error:
    detail = type(error).__name__ + ": " + str(error)
    if not launch_attempted:
        # No Popen was attempted. Preserve the failure as a nonzero result and
        # acknowledge an empty process tree; this is not successful execution.
        (root / "err").write_text(detail + "\n")
        (root / "out").touch()
        (root / "rc").write_text("125\n")
        status({"state": "stopped", "return_code": 125, "error": detail,
                "reason": "startup_failed_before_child", "command_started": False})
        (root / "done").touch()
    else:
        status({"state": "failed", "error": detail, "command_started": "unconfirmed"})
    raise
"""
)
