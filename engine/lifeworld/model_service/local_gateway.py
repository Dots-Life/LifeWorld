"""Run the local model gateway for single-machine trials.

    python -m lifeworld.model_service.local_gateway \
        --models models.yaml --credentials model.env --state DIR [--port 4000]

``models.yaml`` is a standard LiteLLM ``model_list``; every ``api_key`` is an
``os.environ/NAME`` reference resolved from ``--credentials`` (a 0600 env file
of ``NAME=value`` / ``export NAME=value`` lines). The gateway is the same
LiteLLM service the trial controller expects: it binds per-trial identities,
records model evidence and admits only models whose declared protocols pass
the preflight. Prints one JSON line ``{"base_url": ..., "state": ...}`` once
ready, then serves until terminated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import httpx

from .configuration import configured_models, prepare_service
from .dump import write_json


def read_env_file(path: Path) -> dict[str, str]:
    if path.stat().st_mode & 0o077:
        raise SystemExit(f"{path} must not be readable by group or others (chmod 600)")
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        name, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[name.strip()] = value
    return values


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4000)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()

    models = configured_models(args.models)
    credentials = read_env_file(args.credentials)
    state = args.state.resolve()
    prepare_service(
        state,
        models,
        default_model=models[0]["model_name"],
        litellm_revision=os.environ.get("LIFEWORLD_LITELLM_REVISION", "community"),
    )
    environment = {
        **os.environ,
        **credentials,
        "LIFEWORLD_MODEL_GATEWAY_STATE": str(state),
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    log = (state / "gateway.log").open("a")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lifeworld.model_service.supervisor",
            "--workers",
            str(args.workers),
            "--config",
            str(state / "litellm.yaml"),
            "--host",
            args.host,
            "--port",
            str(args.port),
        ],
        env=environment,
        stdout=log,
        stderr=subprocess.STDOUT,
    )

    def stop(*_):
        process.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    url = f"http://{args.host}:{args.port}"
    deadline = time.monotonic() + 300
    with httpx.Client(timeout=2, trust_env=False) as client:
        while True:
            if process.poll() is not None:
                raise SystemExit(f"model gateway exited; see {state / 'gateway.log'}")
            try:
                if client.get(url + "/health/liveliness").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                process.terminate()
                raise SystemExit("model gateway did not become ready")
            time.sleep(0.5)

    from .preflight import inspect_catalog

    os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"] = str(state)
    asyncio.run(inspect_catalog(state, url, models))
    availability = json.loads((state / "availability.json").read_text())
    failed = {
        name: row["unavailable_reason"]
        for name, row in availability.items()
        if not row["protocols"]
    }
    write_json(state / "local-gateway.json", {"base_url": url, "pid": process.pid})
    print(
        json.dumps(
            {
                "base_url": url,
                "state": str(state),
                "models": {k: v["protocols"] for k, v in availability.items()},
                "unavailable": failed,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    sys.exit(process.wait())


if __name__ == "__main__":
    main()
