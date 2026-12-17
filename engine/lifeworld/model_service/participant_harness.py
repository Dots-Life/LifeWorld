"""Run the native participant harness sidecar for single-machine trials.

    python -m lifeworld.model_service.participant_harness --state DIR

Serves ``lifeworld.model_service.participant_server:app`` on a private Unix
socket at ``DIR/participants.sock`` (mode 0600). The Engine's Actor model
requests reach this socket through the model gateway's
``participant_proxy`` relay (``/participants/*``), never directly: the
gateway and this sidecar share nothing but that one socket path and the
``LIFEWORLD_MODEL_GATEWAY_STATE`` directory, matching the Kubernetes
deployment where this runs as a routine the trusted controller owns
("Trusted Harbor-runtime sidecar for native participant sessions" --
participant_server.py). ``run_local_trial.sh`` starts this inside the
controller container (it needs harbor_cua's Claude SDK, not the gateway's
LiteLLM environment) alongside the model gateway, both pointed at the same
--state directory.

Prints one JSON line ``{"socket": ...}`` once bound, then serves until
terminated.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()

    state = args.state.resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"] = str(state)

    socket_path = state / "participants.sock"
    socket_path.unlink(missing_ok=True)

    import uvicorn

    from .participant_server import app

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    config = uvicorn.Config(app, uds=str(socket_path), log_level="warning")
    server = uvicorn.Server(config)
    print(json.dumps({"socket": str(socket_path)}), flush=True)

    # uvicorn.server.Server.startup() hardcodes 0o666 on a freshly bound UDS
    # socket (it only preserves an existing file's mode, and nothing can
    # exist at this path yet -- create_unix_server refuses to bind over any
    # existing path, socket or not). Narrow that window from the outside:
    # run the server on a thread and reclaim 0600 the instant it reports
    # started, rather than leaving a world-writable socket for this
    # process's lifetime.
    def tighten_permissions():
        deadline = time.monotonic() + 30
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        if socket_path.is_socket():
            os.chmod(socket_path, 0o600)

    threading.Thread(target=tighten_permissions, daemon=True).start()
    try:
        server.run()
    finally:
        socket_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
