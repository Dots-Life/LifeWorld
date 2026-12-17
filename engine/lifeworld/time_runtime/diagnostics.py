"""Bounded host health evidence; no command lines, environments or credentials."""

from pathlib import Path
import time


def host_health(pids=()):
    result = {"captured_at": time.time(), "host": {}, "processes": {}}
    for root, names in (
        (
            Path("/proc"),
            ("loadavg", "meminfo", "pressure/cpu", "pressure/io", "pressure/memory"),
        ),
        (
            Path("/sys/fs/cgroup"),
            (
                "cpu.max",
                "cpu.stat",
                "memory.current",
                "memory.max",
                "memory.events",
                "io.stat",
            ),
        ),
    ):
        for name in names:
            path = root / name
            try:
                with path.open() as stream:
                    result["host"][str(path)] = stream.read(8192)
            except OSError:
                pass
    for pid in tuple(pids)[:32]:
        if type(pid) is not int or pid <= 0:
            continue
        process = {}
        for name in ("comm", "status", "io", "schedstat", "wchan"):
            try:
                with (Path("/proc") / str(pid) / name).open() as stream:
                    process[name] = stream.read(8192)
            except OSError:
                pass
        result["processes"][str(pid)] = process
    return result
