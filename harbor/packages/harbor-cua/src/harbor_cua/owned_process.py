"""Bind trusted local subprocesses to the lifetime of their explicit owner."""

import ctypes
import os
from pathlib import Path
import shlex
import signal
import sys


def owned_cli(root: Path, executable: Path) -> Path:
    """Keep the native SDK's public CLI interface, including version probes."""
    if sys.platform != "linux":
        raise RuntimeError("local native process ownership requires Linux")
    launcher = root / "owned-native-cli"
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        str(os.getpid()),
        str(executable.resolve(strict=True)),
    ]
    launcher.write_text("#!/bin/sh\nexec " + shlex.join(command) + ' "$@"\n')
    launcher.chmod(0o700)
    return launcher


def main() -> None:
    if sys.platform != "linux":
        raise RuntimeError("local native process ownership requires Linux")
    owner = int(sys.argv[1])
    command = sys.argv[2:]
    if owner < 1 or not command or not Path(command[0]).is_absolute():
        raise ValueError("native subprocess requires an owner and absolute executable")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "could not bind native subprocess lifetime")
    # An owner can die between spawning this process and installing the signal.
    if os.getppid() != owner:
        raise RuntimeError("native subprocess owner exited during startup")
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
