"""Own shared inference admission and every independent model worker process."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

from .admission import model_limits


def bind_parent_lifetime():
    """Workers cannot outlive their owner, including an uncatchable owner death."""
    owner = int(os.environ["LIFEWORLD_MODEL_OWNER_PID"])
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "could not bind gateway owner lifetime")
    if os.getppid() != owner:
        raise RuntimeError("gateway owner exited during child startup")


def validate_workers(models, workers):
    if workers < 1:
        raise ValueError("model gateway workers must be positive")
    model_limits(models)
    if workers > 1 and any(
        any(
            row.get(section, {}).get(key) is not None
            for section in ("litellm_params", "model_info")
        )
        or row.get(key) is not None
        for row in models
        for key in ("rpm", "tpm")
    ):
        raise ValueError(
            "multi-worker model routing requires a shared RPM/TPM backend; "
            "this deployment supports single-worker rate quotas only. "
            "Select the intended model aliases explicitly; never multiply provider quotas."
        )


def ready(path):
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(str(path))
            client.sendall(b'{"operation":"health"}\n')
            return json.loads(client.recv(1024)) == {"status": "ready"}
    except (OSError, ValueError):
        return False


def check_listener_available(host, port):
    """Refuse to join another gateway's reuse-port group."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as exclusive:
        # Match the workers' restart behavior for retired TCP connections.
        # Deliberately omit SO_REUSEPORT: an active listener must still block
        # this probe instead of sharing traffic with a second admission owner.
        exclusive.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        exclusive.bind((host, port))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    root = Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"])
    validate_workers(json.loads((root / "models.json").read_text()), args.workers)
    check_listener_available(args.host, args.port)
    children = []
    workers = []
    stopping = False
    restarts = []
    env = {**os.environ, "LIFEWORLD_MODEL_OWNER_PID": str(os.getpid())}

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    def start(module, *arguments):
        child = subprocess.Popen(
            [sys.executable, "-m", module, *arguments], env=env, start_new_session=True
        )
        children.append(child)
        return child

    def worker():
        return start(
            "lifeworld.model_service.server",
            "--config",
            args.config,
            "--host",
            args.host,
            "--port",
            str(args.port),
        )

    def receipt():
        (root / "workers.json").write_text(
            json.dumps(
                {
                    "supervisor_pid": os.getpid(),
                    "admission_pid": admission.pid,
                    "gateway_worker_pids": [p.pid for p in workers],
                    "workers": args.workers,
                    "worker_restarts": len(restarts),
                    "listener": "independent_reuseport",
                }
            )
            + "\n"
        )

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        admission = start("lifeworld.model_service.admission")
        for _ in range(100):
            if stopping or admission.poll() is not None:
                raise RuntimeError("model admission service exited during startup")
            if ready(root / "admission.sock"):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("model admission service did not become ready")
        workers.extend(worker() for _ in range(args.workers))
        receipt()
        while not stopping:
            if admission.poll() is not None:
                raise RuntimeError(
                    "global admission owner exited; stopping all inference workers"
                )
            for i, child in enumerate(workers):
                if child.poll() is not None:
                    now = time.monotonic()
                    restarts.append(now)
                    if sum(at > now - 60 for at in restarts) > 3:
                        raise RuntimeError(
                            "model workers repeatedly exited; stopping gateway"
                        )
                    workers[i] = worker()
                    receipt()
            time.sleep(0.2)
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        deadline = time.monotonic() + 35
        for child in reversed(children):
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    main()
