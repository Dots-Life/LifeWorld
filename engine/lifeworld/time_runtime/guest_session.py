"""Private guest session lifetime; copied without World or host credentials.

Every desktop/process child enters the same root-owned cgroup before dropping
privileges. At termination the kernel freezer closes that execution lifetime;
FIFREEZE then makes the root block image a complete, read-only evidence source.
Neither operation thaws an ended episode or runs an evaluated command.
"""

import fcntl
import os
import select
import sys
import time
from pathlib import Path

GROUP = Path("/sys/fs/cgroup/user.slice/user-1000.slice")
# Agent-visible cgroup names follow an ordinary systemd user session (v3.6 F-1):
# the primary harness, terminal tool children and cron jobs.
WORK = "session-2.scope"
WORK_CLI = "vte-spawn-1.scope"
BACKGROUND = "app-cron.scope"
FIFREEZE = 0xC0045877


def launch_argv(
    argv, uid, gid, *, work=False, work_cli=False, unrestricted_work=False
):
    if work_cli and not work:
        raise ValueError("work_cli requires work mode")
    if work_cli and unrestricted_work:
        raise ValueError("work_cli cannot run as trusted controller work")
    if unrestricted_work and not work:
        raise ValueError("unrestricted work requires a work process")
    # Controller-only probes run with the desktop parent cgroup so they can
    # operate the same product surfaces as trusted desktop applications. Agent
    # processes remain in `work`, where product sockets and private files are
    # denied by the guest kernel.
    mode = (
        "controller"
        if unrestricted_work
        else "work_cli"
        if work_cli
        else "work"
        if work
        else "desktop"
    )
    return [
        "/usr/bin/python3",
        "-I",
        str(Path(__file__).resolve()),
        str(uid),
        str(gid),
        mode,
        *argv,
    ]


def freeze_users():
    """Stop the complete user cgroup and return its actual kernel receipt time."""
    events = os.open(GROUP / "cgroup.events", os.O_RDONLY | os.O_CLOEXEC)
    try:
        poll = select.poll()
        poll.register(events, select.POLLPRI | select.POLLERR)
        (GROUP / "cgroup.freeze").write_text("1\n")
        while True:
            os.lseek(events, 0, os.SEEK_SET)
            state = dict(
                line.split() for line in os.read(events, 4096).decode().splitlines()
            )
            if state.get("frozen") == "1":
                break
            poll.poll()
        users_frozen_ns = time.time_ns()
    finally:
        os.close(events)
    return users_frozen_ns


def freeze_filesystem(*, users_frozen_ns=None):
    """Preserve an earlier user freeze, then return actual filesystem completion."""
    if users_frozen_ns is None:
        users_frozen_ns = freeze_users()
    elif type(users_frozen_ns) is not int or users_frozen_ns < 0:
        raise ValueError("invalid private user-freeze receipt")
    root = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        # The kernel flushes dirty data, journal and metadata, and blocks new
        # filesystem writers before this ioctl returns. os.sync alone does not.
        fcntl.ioctl(root, FIFREEZE, 0)
        filesystem_frozen_ns = time.time_ns()
    finally:
        os.close(root)
    return {
        "users_frozen_ns": users_frozen_ns,
        "filesystem_frozen_ns": filesystem_frozen_ns,
    }


def begin_inspection():
    """Retire every process-channel descendant before resuming the desktop.

    The controller must copy the frozen block image before this private command.
    No prior process may be resumed into the inspection phase.
    """
    retire_work_and_thaw()
    return {"inspection": True, "previous_work_reaped": True}


def retire_work_and_thaw():
    """Resume applications only after terminating the ended execution cgroup.

    The trusted host must seal the frozen disk before calling this operation.
    Inspection and personal workspaces use the same kernel isolation boundary.
    """
    groups = (GROUP / WORK, GROUP / WORK_CLI)
    for group in groups:
        if group.exists():
            (group / "cgroup.kill").write_text("1\n")
    root = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.ioctl(root, 0xC0045878, 0)  # FITHAW, after the immutable copy exists.
    finally:
        os.close(root)
    (GROUP / "cgroup.freeze").write_text("0\n")
    deadline = time.monotonic() + 10
    while any(
        group.exists() and "populated 1" in (group / "cgroup.events").read_text()
        for group in groups
    ):
        if time.monotonic() >= deadline:
            raise RuntimeError("ended execution processes were not reaped")
        time.sleep(0.01)
    return {"previous_work_reaped": True}


def retire_workspace_work():
    """Terminate execution descendants while applications and files remain live."""
    groups = (GROUP / WORK, GROUP / WORK_CLI)
    for group in groups:
        if group.exists():
            (group / "cgroup.kill").write_text("1\n")
    deadline = time.monotonic() + 10
    while any(
        group.exists() and "populated 1" in (group / "cgroup.events").read_text()
        for group in groups
    ):
        if time.monotonic() >= deadline:
            raise RuntimeError("workspace execution processes were not reaped")
        time.sleep(0.01)
    return {"kind": "workspace_execution", "work_reaped_ns": time.time_ns()}


USER_CRONTAB = Path("/var/spool/cron/crontabs/user")
AT_SPOOLS = (Path("/var/spool/cron/atjobs"), Path("/var/spool/at"))
CENSUS_COVERAGE = "user_slice"


def _read(path, limit=4096):
    try:
        with open(path, "rb") as stream:
            return stream.read(limit)
    except OSError:
        return None


def _raise(error):
    raise error


def _slice_members():
    """All PIDs in the user slice: its own cgroup and every descendant cgroup.

    The slice root holds the desktop session (``xfce4-session`` and what it
    launches, including GUI terminal emulators and the shells they run);
    ``session-2.scope``/``vte-spawn-1.scope``/``app-cron.scope`` hold harness
    work, tool commands and cron. Every uid-1000 process is in this subtree by
    construction: ``launch_argv`` enters it before dropping privileges, and the
    root-owned 0700 parent forbids leaving it. Returns ``None`` when any cgroup
    cannot be read (undecidable).
    """
    if not GROUP.is_dir():
        return None
    members = []
    try:
        for directory, _, files in os.walk(GROUP, onerror=_raise):
            if "cgroup.procs" not in files:
                raise OSError("cgroup without cgroup.procs: " + directory)
            text = (Path(directory) / "cgroup.procs").read_text()
            rel = os.path.relpath(directory, GROUP)
            members.extend((int(pid), rel) for pid in text.split())
    except (OSError, ValueError):
        return None
    return members


def _process(pid, cgroup):
    stat = _read(f"/proc/{pid}/stat")
    if stat is None:
        return None  # exited between the cgroup read and this read
    text = stat.decode("utf-8", "replace")
    # comm may contain spaces/parens; fields follow the last ')'.
    comm = text[text.index("(") + 1 : text.rindex(")")]
    fields = text[text.rindex(")") + 2 :].split()
    cmdline = (_read(f"/proc/{pid}/cmdline", 2048) or b"").split(b"\0")
    try:
        exe = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        exe = None
    wchan = (_read(f"/proc/{pid}/wchan", 128) or b"").decode("ascii", "replace")
    # "<nr> <arg0> ..." for a task blocked in a syscall, "running", or None
    # where the kernel does not provide it. Never inferred.
    syscall = _read(f"/proc/{pid}/syscall", 256)
    uid = None
    for line in (_read(f"/proc/{pid}/status", 8192) or b"").splitlines():
        if line.startswith(b"Uid:"):
            uid = int(line.split()[2])  # effective uid
            break
    return {
        "pid": pid,
        "ppid": int(fields[1]),
        "state": fields[0],
        "start_ticks": int(fields[19]),
        "comm": comm,
        "exe": exe,
        "argv": [part.decode("utf-8", "replace") for part in cmdline if part][:16],
        "wchan": wchan,
        "syscall": syscall.decode("ascii", "replace").split()
        if syscall is not None
        else None,
        "uid": uid,
        "cgroup": cgroup,
    }


def agent_census():
    """Read-only census of every process in the user slice (I-17 condition 4).

    Covers the desktop cgroup as well as the agent scopes, so a command typed
    into a GUI terminal is visible; the host classifies each row. Runs in the
    root-owned process channel, outside the user slice. It only reads
    cgroupfs/procfs and spool files: no process is started, signalled or
    traced, so the census cannot itself become agent activity or a guest timer.
    """
    started = time.perf_counter_ns()
    scopes = {}
    processes = []
    complete = True
    members = _slice_members()
    if members is None:
        complete = False
        members = []
    for pid, cgroup in members:
        scopes[cgroup] = scopes.get(cgroup, 0) + 1
        row = _process(pid, cgroup)
        if row is not None:
            processes.append(row)
    crontab = _read(USER_CRONTAB, 65536)
    at_jobs = []
    for spool in AT_SPOOLS:
        try:
            at_jobs.extend(
                entry.name
                for entry in spool.iterdir()
                if entry.is_file() and not entry.name.startswith(".")
            )
        except FileNotFoundError:
            continue
        except OSError:
            complete = False
    return {
        "complete": complete,
        # Host-side rule requires this coverage; older guests only read the
        # three agent scopes and cannot see GUI-terminal shells.
        "coverage": CENSUS_COVERAGE,
        "scopes": scopes,
        "processes": processes,
        "user_crontab": crontab.decode("utf-8", "replace")
        if crontab is not None
        else None,
        "at_jobs": sorted(at_jobs),
        "observed_ns": time.time_ns(),
        "cost_ns": time.perf_counter_ns() - started,
    }


def main():
    uid, gid = int(sys.argv[1]), int(sys.argv[2])
    if os.geteuid() != 0 or uid <= 0 or gid <= 0 or len(sys.argv) < 5:
        raise ValueError("private session launcher requires an unprivileged identity")
    # The child cannot execute supplied code, including Python startup hooks,
    # before the kernel has registered it in the session execution boundary.
    if sys.argv[3] == "work":
        group = GROUP / WORK
    elif sys.argv[3] == "work_cli":
        group = GROUP / WORK_CLI
    elif sys.argv[3] == "controller":
        group = GROUP
    elif sys.argv[3] == "desktop":
        group = GROUP
    else:
        raise ValueError("unknown private session execution mode")
    group.mkdir(exist_ok=True)
    (group / "cgroup.procs").write_text(str(os.getpid()))
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.execvpe(sys.argv[4], sys.argv[4:], os.environ)


if __name__ == "__main__":
    main()
