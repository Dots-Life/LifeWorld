"""X11 session and window readiness under one caller-owned host deadline."""

import re
import os
import subprocess
import sys
import time


def transient_connection(result):
    return result.returncode == 1 and (
        re.match(
            r"X Error of failed request:\s+(?:BadWindow \(invalid Window parameter\)"
            r"|BadDrawable \(invalid Pixmap or Window parameter\))",
            result.stderr,
        )
        or re.fullmatch(
            r"Error: Can't open display: [^\n]*\nFailed creating new xdo instance\s*",
            result.stderr,
        )
        or re.fullmatch(r"xprop:  ?unable to open display [^\n]+\s*", result.stderr)
    )


def query(argv):
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    if result.returncode == 0:
        return result.stdout
    if transient_connection(result):
        return None
    raise RuntimeError(
        f"desktop query exited with {result.returncode}: {result.stderr}"
    )


def supporting_window(value):
    if value is None:
        return None
    match = re.search(
        r"_NET_SUPPORTING_WM_CHECK\(WINDOW\): window id # (0x[0-9a-fA-F]+)", value
    )
    return int(match[1], 16) if match else None


def wait_for_desktop_session():
    """Require the active EWMH owner, not just a listening X socket.

    The root and child must agree on ownership; a stale root property must not
    admit the agent. Only queries are retried. The controller cancels this
    native process at its host deadline, including a blocked X11 handshake.
    """
    if not os.environ.get("DISPLAY"):
        raise RuntimeError("desktop readiness requires the user's DISPLAY")
    while True:
        geometry = query(["xdotool", "getdisplaygeometry"])
        if geometry is not None and re.fullmatch(
            r"[1-9][0-9]* [1-9][0-9]*\s*", geometry
        ):
            owner = supporting_window(
                query(["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"])
            )
            if owner:
                child = query(
                    [
                        "xprop",
                        "-id",
                        hex(owner),
                        "_NET_SUPPORTING_WM_CHECK",
                        "_NET_WM_NAME",
                    ]
                )
                if (
                    child is not None
                    and supporting_window(child) == owner
                    and re.search(r'_NET_WM_NAME\(UTF8_STRING\) = ".+"', child)
                ):
                    print("desktop session ready", flush=True)
                    return
        time.sleep(0.25)


if __name__ == "__main__":
    if sys.argv[1:] != ["--desktop-session"]:
        raise ValueError("Expected --desktop-session")
    wait_for_desktop_session()
