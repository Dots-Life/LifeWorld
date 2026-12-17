"""Preflight and publish a new model independently of the platform lifecycle."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import httpx

from .configuration import (
    ENDPOINT_PROTOCOLS,
    configured_models,
    model_digest,
    prepare_service,
)
from .dump import write_json
from .registry import append_registry, read_registry, resolved_model
from .supervisor import validate_workers


def credential_environment(model: dict, path: Path) -> dict[str, str]:
    values = {}

    def collect(original, resolved):
        if isinstance(original, str) and original.startswith("os.environ/"):
            values[original.removeprefix("os.environ/")] = resolved
        elif isinstance(original, dict):
            for key, value in original.items():
                collect(value, resolved[key])
        elif isinstance(original, list):
            for value, replacement in zip(original, resolved, strict=True):
                collect(value, replacement)

    collect(model, resolved_model(model, credential_path=path))
    return values


def validate_preflight(model: dict, checked: dict) -> None:
    expected = {
        ENDPOINT_PROTOCOLS[path] for path in model["model_info"]["supported_endpoints"]
    }
    if (
        checked.get("digest") != model_digest(model)
        or checked.get("unavailable_reason")
        or set(checked.get("protocols", [])) != expected
    ):
        raise ValueError("new model did not pass every declared native protocol")


def preflight(model: dict, credentials: Path, evidence: Path) -> dict:
    """An owned, isolated gateway tests the candidate before it is published."""
    from . import preflight as module

    evidence.mkdir(parents=True, mode=0o700, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="lifeworld-model-check-") as temporary:
        state = Path(temporary)
        prepare_service(
            state,
            [model],
            default_model=model["model_name"],
            litellm_revision=os.environ["LIFEWORLD_LITELLM_REVISION"],
        )
        environment = {
            **os.environ,
            **credential_environment(model, credentials),
            "LIFEWORLD_MODEL_GATEWAY_STATE": str(state),
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        }
        # The probe owns no production registry, archive or participant sessions.
        for name in (
            "LIFEWORLD_MODEL_REGISTRY_ROOT",
            "LIFEWORLD_MODEL_EVIDENCE_DIR",
            "LIFEWORLD_MODEL_OWNER_PID",
        ):
            environment.pop(name, None)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        log_path = evidence / "preflight.log"
        with log_path.open("w") as log:
            log_path.chmod(0o600)
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "lifeworld.model_service.supervisor",
                    "--workers",
                    "2",
                    "--config",
                    str(state / "litellm.yaml"),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 120
                with httpx.Client(timeout=2, trust_env=False) as client:
                    while True:
                        if process.poll() is not None:
                            raise RuntimeError("model preflight gateway exited")
                        try:
                            if (
                                client.get(url + "/health/liveliness").status_code
                                == 200
                            ):
                                break
                        except httpx.HTTPError:
                            pass
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                "model preflight gateway startup timed out"
                            )
                        time.sleep(0.2)
                asyncio.run(module.inspect_catalog(state, url, [model]))
                checked = json.loads((state / "availability.json").read_text())[
                    model["model_name"]
                ]
                write_json(evidence / "availability.json", checked)
                for path in state.glob("preflight-*.json"):
                    write_json(evidence / path.name, json.loads(path.read_text()))
                validate_preflight(model, checked)
                return checked
            finally:
                process.terminate()
                try:
                    process.wait(timeout=40)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def register(definition: Path) -> dict:
    root = Path(os.environ["LIFEWORLD_MODEL_REGISTRY_ROOT"])
    current = read_registry(root)
    rows = configured_models(definition)
    if len(rows) != 1 or rows[0]["model_name"] != definition.stem:
        raise ValueError("definition must contain exactly its filename model alias")
    model = rows[0]
    name = model["model_name"]
    existing = next(
        (row for row in current["models"] if row["model_name"] == name), None
    )
    if existing is not None:
        if existing != model:
            raise ValueError("cannot change an existing model alias; use a new alias")
        return {
            "model": name,
            "revision": current["revision"],
            "already_registered": True,
        }
    validate_workers([model], int(os.environ.get("LIFEWORLD_MODEL_PROXY_WORKERS", "1")))
    evidence = root / "checks" / (name + "-" + uuid4().hex)
    checked = preflight(
        model, Path(os.environ["LIFEWORLD_MODEL_CREDENTIAL_ENV"]), evidence
    )
    published = append_registry(
        root, model, checked, expected_revision=current["revision"]
    )
    receipt = {
        "model": name,
        "revision": published["revision"],
        "digest": model_digest(model),
        "protocols": checked["protocols"],
        "platform_restarted": False,
        "evidence": str(evidence),
    }
    write_json(evidence / "registration.json", receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("definition", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(register(args.definition.resolve(strict=True)), ensure_ascii=False)
    )


if __name__ == "__main__":
    main()
