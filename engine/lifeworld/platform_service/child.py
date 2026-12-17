"""Bind a service to its supervisor before replacing this process."""

import ctypes
import os
import signal
import sys


def main():
    owner = int(os.environ["LIFEWORLD_SERVICE_OWNER_PID"])
    libc = ctypes.CDLL(None, use_errno=True)
    # The live supervisor owns graceful shutdown. If it dies, a service must
    # not ignore/catch SIGTERM and overlap its replacement controller.
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "could not bind service lifetime")
    if os.getppid() != owner:
        raise RuntimeError("platform supervisor exited during service startup")
    os.execvpe(sys.argv[1], sys.argv[1:], os.environ)


if __name__ == "__main__":
    main()
