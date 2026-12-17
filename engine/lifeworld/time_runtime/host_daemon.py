"""Run one native provider on a trusted Linux host, using private configuration.

The controller obtains connection details from a mode-0600 file. These HTTP
listeners bind to one explicit controller address, outside the guest gateway
subnet. They are never exposed as guest application ports.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import os
from pathlib import Path
import secrets
import signal
import stat
import subprocess
import time

from .daemon import NativeGuestDaemon, NativeGuestService, identity
from .guest import (
    DEFAULT_DESKTOP_LOCALE,
    DEFAULT_DESKTOP_TIMEZONE,
    validate_desktop_locale,
    validate_desktop_timezone,
)
from .host_resources import prepare_host_resources
from .network import GatewayPolicy, GatewayPort
from .provider import GuestArtifacts, NativeProvider
from .world_port import WorldPort


def load_config(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("native host config must be a private owner-only file")
        config = json.load(stream)
    required = {
        "run_id",
        "directory",
        "artifact_manifest",
        "world_url",
        "world_headers",
        "network",
        "memory_mb",
        "bootstrap_timeout_sec",
        "host_lifetime_sec",
        "control_host",
        "gateway_targets",
        "lifecycle",
        "world_deadline_at",
    }
    optional = {
        "desktop_locale",
        "desktop_timezone",
    }
    if type(config) is not dict or not (required <= set(config) <= required | optional):
        raise ValueError("native host config has an incompatible shape")
    if "desktop_locale" in config:
        validate_desktop_locale(config["desktop_locale"])
    if "desktop_timezone" in config:
        validate_desktop_timezone(config["desktop_timezone"])
    identity(config["run_id"])
    if config["lifecycle"] not in {"evaluation", "workspace"}:
        raise ValueError("native host requires an explicit lifecycle owner")
    from .deadline import deadline_ns

    deadline_ns(config["world_deadline_at"])
    if config["lifecycle"] == "workspace" and config["world_deadline_at"] is not None:
        raise ValueError("workspace lifetime cannot own a task world deadline")
    for field in ("directory", "artifact_manifest"):
        if type(config[field]) is not str or not Path(config[field]).is_absolute():
            raise ValueError("native host paths must be absolute")
    if type(config["world_url"]) is not str or not config["world_url"].endswith(
        "/native-time"
    ):
        raise ValueError("native host requires the private World time endpoint")
    if type(config["world_headers"]) is not dict or any(
        type(k) is not str or type(v) is not str
        for k, v in config["world_headers"].items()
    ):
        raise ValueError("native World headers must be explicit text")
    network = config["network"]
    if (
        type(network) is not dict
        or set(network) != {"subnet", "ports"}
        or type(network["ports"]) is not list
    ):
        raise ValueError("native host requires an explicit gateway policy")
    ports = []
    for item in network["ports"]:
        if type(item) is not dict or set(item) != {"protocol", "port"}:
            raise ValueError("native gateway port has an incompatible shape")
        ports.append(GatewayPort(**item))
    policy = GatewayPolicy(network["subnet"], tuple(ports))
    from .gateway import GatewayRelays

    if type(config["gateway_targets"]) is not list or not config["gateway_targets"]:
        raise ValueError("native host requires explicit product/model forwards")
    GatewayRelays(policy.gateway, config["gateway_targets"])
    address = ipaddress.ip_address(config["control_host"])
    if (
        address.version != 4
        or address.is_unspecified
        or address.is_multicast
        or not address.is_private
        or address in ipaddress.ip_network(policy.subnet)
    ):
        raise ValueError(
            "native controller must bind a private host address outside the guest gateway"
        )
    lifetime = config["host_lifetime_sec"]
    if (
        type(lifetime) not in (int, float)
        or not math.isfinite(lifetime)
        or not 0 < lifetime <= 604800
    ):
        raise ValueError("native host lifetime must be bounded by real host time")
    return config, policy


async def serve(config_path):
    config, policy = load_config(config_path)
    directory = Path(config["directory"])
    # Creation is exclusive: a prior run is evidence, never a restartable OS.
    directory.mkdir(mode=0o700, parents=False, exist_ok=False)
    resources = prepare_host_resources(config["memory_mb"])
    (directory / "host-resources.json").write_text(json.dumps(resources) + "\n")
    world = WorldPort(
        config["world_url"], config["world_headers"], run_id=config["run_id"]
    )
    provider = NativeProvider(
        artifacts=GuestArtifacts.load(Path(config["artifact_manifest"])),
        directory=directory / "guest",
        network_policy=policy,
        world=world,
        memory_mb=config["memory_mb"],
        bootstrap_timeout=config["bootstrap_timeout_sec"],
        gateway_targets=config["gateway_targets"],
        world_deadline_at=config["world_deadline_at"],
        desktop_locale=config.get("desktop_locale", DEFAULT_DESKTOP_LOCALE),
        desktop_timezone=config.get("desktop_timezone", DEFAULT_DESKTOP_TIMEZONE),
    )
    service = NativeGuestService(
        provider,
        run_id=config["run_id"],
        evidence_root=directory / "evidence",
        lifecycle=config["lifecycle"],
        diagnostic_root=directory,
    )
    token, cua_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    daemon = NativeGuestDaemon(service, token=token, cua_token=cua_token)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    reason = "signal"
    try:
        addresses = await daemon.listen(
            private_host=config["control_host"],
            private_port=0,
            cua_host=config["control_host"],
            cua_port=0,
        )
        connection = directory / "connection.json"
        with connection.open("x") as stream:
            connection.chmod(0o600)
            json.dump(
                {
                    "run_id": config["run_id"],
                    "private_url": "http://%s:%d" % addresses["private"],
                    "cua_url": "http://%s:%d" % addresses["cua"],
                    "token": token,
                    "cua_token": cua_token,
                },
                stream,
            )
            stream.write("\n")
        try:
            if service.workspace is None:
                async with asyncio.timeout(config["host_lifetime_sec"]):
                    await stop.wait()
            else:
                service.workspace.retention_deadline = (
                    time.monotonic() + config["host_lifetime_sec"]
                )
                while not stop.is_set():
                    remaining = service.workspace.retention_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("workspace retention expired")
                    try:
                        await asyncio.wait_for(stop.wait(), min(30, remaining))
                    except TimeoutError:
                        continue
        except TimeoutError:
            reason = "host_lifetime_expired"
    finally:
        try:
            await daemon.close()
        finally:
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(signum)
        (directory / "closed.json").write_text(
            json.dumps(
                {"run_id": config["run_id"], "reason": reason, "state": service.state}
            )
            + "\n"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    # Kernel-frozen block images are mounted only in this private namespace.
    # The host's global mount table is never a verifier workspace.
    import ctypes

    if ctypes.CDLL(None, use_errno=True).unshare(0x00020000) != 0:
        raise OSError(
            ctypes.get_errno(), "native host requires a private mount namespace"
        )
    subprocess.run(["mount", "--make-rprivate", "/"], check=True)
    asyncio.run(serve(args.config))
