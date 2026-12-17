"""Run the native guest on this machine (v3.7 local backend).

The ECS and Nex carriers deliver the same lifecycle scripts to a remote
trusted host; on a single machine that host is the controller's own machine.
``NativeCarrier`` only needs three things from a carrier:

* ``command(script, timeout)``: run a shell script as root on the host;
* ``control_host``: the address that reaches the host daemon it starts;
* ``stop(delete)``: release what the run left on the host.

Root is required by the host daemon (network namespace, nftables, guest
devices). When the controller is not root, scripts run through ``sudo -n``;
a missing passwordless sudo rule fails at ``start`` with an explicit error,
never in the middle of a Trial.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

#: Fixed by NativeCarrier: per-run directories and the bundle cache.
RUNS_ROOT = Path("/var/lib/computer/runs")
_RUN_ID = re.compile(r"computer-[0-9a-f]{24}")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_CAPABILITY_BITS = {"NET_ADMIN": 12, "SYS_ADMIN": 21}


def _has_capability(name: str) -> bool:
    """Whether this process holds a capability in its effective set."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("CapEff:"):
                return bool(int(line.split()[1], 16) >> _CAPABILITY_BITS[name] & 1)
    except OSError:
        pass
    return False


class LocalHostCarrier:
    kind = "local"

    def __init__(self, environment):
        self.environment = environment
        self._kwargs = environment._kwargs
        self._sudo: list[str] = []
        self._tainted = False
        self._started = False

    # -- lifecycle -----------------------------------------------------------

    async def start(self, force_build):
        del force_build  # nothing to build: the guest bundle is pinned
        if os.geteuid() != 0:
            if shutil.which("sudo") is None:
                raise RuntimeError(
                    "the local backend needs root for the guest host daemon; "
                    "run the controller as root or install sudo"
                )
            self._sudo = ["sudo", "-n", "--"]
            probe = await self._run(["true"], timeout=15)
            if probe[2] != 0:
                raise RuntimeError(
                    "the local backend needs passwordless sudo for the guest "
                    "host daemon (sudo -n true failed)"
                )
        for tool in ("python3", "tar", "ip", "nft"):
            if shutil.which(tool) is None:
                raise RuntimeError(
                    f"the local backend requires {tool!r} on PATH"
                    + (" (install nftables)" if tool == "nft" else "")
                )
        # The host daemon creates a network namespace with a default-deny
        # nftables policy for every guest. Inside a container that needs
        # CAP_NET_ADMIN and CAP_SYS_ADMIN (e.g. --cap-add NET_ADMIN,SYS_ADMIN).
        missing = [name for name in ("NET_ADMIN", "SYS_ADMIN") if not _has_capability(name)]
        if missing and not self._sudo:
            raise RuntimeError(
                "the local backend needs capabilities "
                + ", ".join("CAP_" + name for name in missing)
                + " to isolate guest networks; run on a host or VM with root, "
                "or start this container with --cap-add "
                + ",".join(missing)
            )
        self._started = True

    def resolve_start_timeout_sec(self, default):
        return default

    def runtime_metadata(self):
        return {"lifeworld_carrier": self.kind, "lifeworld_carrier_host": "localhost"}

    @property
    def control_host(self):
        return "127.0.0.1"

    def taint(self):
        # A long-lived local host is reused; cleanup happens in ``stop``.
        self._tainted = True

    # -- commands ------------------------------------------------------------

    async def _run(self, argv, *, timeout, stdin=None):
        process = await asyncio.create_subprocess_exec(
            *self._sudo,
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin), timeout=timeout + 30
            )
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        return stdout.decode(errors="replace"), stderr.decode(errors="replace"), process.returncode

    async def command(self, script, timeout):
        if not self._started:
            raise RuntimeError("local carrier has not been started")
        stdout, stderr, code = await self._run(
            [
                "timeout",
                "--signal=TERM",
                "--kill-after=10",
                str(timeout),
                "/bin/sh",
                "-c",
                "set -eu\n" + script,
            ],
            timeout=timeout,
        )
        if code:
            # Lifecycle scripts carry management tokens; NativeCarrier replaces
            # this error with a generic one, so keep only a short tail here.
            raise RuntimeError(
                "native carrier lifecycle command failed: " + stderr[-2000:]
            )
        return stdout

    async def connect(self, value):
        for key in ("private_url", "cua_url"):
            if urlsplit(value[key]).hostname not in _LOOPBACK:
                raise RuntimeError("native connection is outside the local host")
        return value

    # -- cleanup -------------------------------------------------------------

    async def stop(self, delete):
        """Remove this Trial's run directory and files after the daemon stops.

        NativeCarrier.close() has already signalled the daemon. Bundles under
        /var/lib/computer/bundles are a content-addressed cache and stay.
        """
        native = getattr(self.environment, "_native_carrier", None)
        run_id = getattr(native, "run_id", None)
        if not delete or not self._started or run_id is None:
            return
        if not _RUN_ID.fullmatch(run_id):
            raise RuntimeError("refusing to clean an unexpected native run id")
        base = RUNS_ROOT / run_id
        pidfile = str(base.with_name(run_id + ".pid"))
        targets = [str(base)] + [
            str(base.with_name(run_id + suffix)) for suffix in (".json", ".log", ".pid")
        ]
        script = (
            "pidfile=" + pidfile + "\n"
            "for _ in $(seq 1 100); do\n"
            '  [ -f "$pidfile" ] || break\n'
            '  pid=$(cat "$pidfile")\n'
            '  kill -0 "$pid" 2>/dev/null || break\n'
            "  sleep 0.2\n"
            "done\n"
            "rm -rf -- " + " ".join(targets) + "\n"
        )
        await self.command(script, 60)
