"""Trusted native startup: pinned artifacts, enforced gateway, World, then OS.

Harbor's environment supplies only a controller-side manifest and private World
port. No download, image preparation, host networking setup or clock fallback is
reachable after World binding. Guest application/persona initialization remains
the caller's work under NativeGuest's initial-input ownership.
"""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import asynccontextmanager
import json
from pathlib import Path
from uuid import uuid4

from .calendar import Calendar
from .guest import (
    Artifact,
    DEFAULT_DESKTOP_LOCALE,
    DEFAULT_DESKTOP_TIMEZONE,
    NativeGuest,
    PreparedGuest,
    validate_desktop_locale,
    validate_desktop_timezone,
)
from .gateway import GatewayRelays
from .network import GatewayNetwork, GatewayPolicy, GatewayPort
from .world_port import WorldPort


@dataclass(frozen=True)
class GuestArtifacts:
    kernel: Artifact
    rootfs: Artifact
    network_device: Artifact
    process_device: Artifact

    @classmethod
    def load(cls, manifest: Path):
        raw = json.loads(manifest.read_text())
        if type(raw) is not dict or set(raw) != set(cls.__dataclass_fields__):
            raise ValueError("native artifact manifest has an incompatible shape")
        artifacts = {}
        for name, item in raw.items():
            if type(item) is not dict or set(item) != {"path", "sha256"}:
                raise ValueError("native artifact requires a path and SHA-256")
            if type(item["path"]) is not str or type(item["sha256"]) is not str:
                raise ValueError("native artifact identity must be explicit text")
            path = Path(item["path"])
            if not path.is_absolute():
                raise ValueError("native artifact path must be absolute")
            artifacts[name] = Artifact(path, item["sha256"])
        return cls(**artifacts)


class NativeProvider:
    """One-shot factory accepted by NativeGuestService; fails closed."""

    def __init__(
        self,
        *,
        artifacts: GuestArtifacts,
        directory: Path,
        network_policy: GatewayPolicy,
        world: WorldPort,
        memory_mb=4096,
        bootstrap_timeout=60,
        gateway_targets=(),
        world_deadline_at=None,
        desktop_locale=DEFAULT_DESKTOP_LOCALE,
        desktop_timezone=DEFAULT_DESKTOP_TIMEZONE,
    ):
        if type(memory_mb) is not int or memory_mb < 1024:
            raise ValueError("native provider requires at least 1024 MiB")
        if (
            type(bootstrap_timeout) not in (int, float)
            or not 0 < bootstrap_timeout <= 600
        ):
            raise ValueError("native provider requires a bounded host startup budget")
        self.artifacts = artifacts
        self.directory = Path(directory)
        self.network_policy = network_policy
        self.world = world
        self.memory_mb, self.bootstrap_timeout = memory_mb, bootstrap_timeout
        self.desktop_locale = validate_desktop_locale(desktop_locale)
        self.desktop_timezone = validate_desktop_timezone(desktop_timezone)
        self.started = False
        self.gateway_targets = tuple(gateway_targets)
        from .deadline import deadline_ns

        self.world_deadline_ns = deadline_ns(world_deadline_at)
        if self.gateway_targets and {
            GatewayPort("tcp", target["port"]) for target in self.gateway_targets
        } != set(network_policy.ports):
            raise ValueError("gateway listeners must exactly match the network policy")

    async def __call__(self):
        if self.started:
            raise RuntimeError("native provider cannot start a second OS lifetime")
        self.started = True
        prepared = await PreparedGuest.prepare(
            self.directory,
            kernel=self.artifacts.kernel,
            rootfs=self.artifacts.rootfs,
            network_device=self.artifacts.network_device,
            process_device=self.artifacts.process_device,
        )
        network = GatewayNetwork(self.network_policy)
        guest = None
        gateways = None
        try:
            await network.start()
            gateways = GatewayRelays(self.network_policy.gateway, self.gateway_targets)
            await network.evidence(self.directory / "network-policy-initial.json")
            state = await self.world.bind()
            await gateways.prepare_tls(
                self.directory / "product-tls", state["epoch_ns"]
            )
            calendar = Calendar(
                state["epoch_ns"],
                self.world.settle,
                self.world.next_event,
                participant_roles={1: "kernel", 2: "device", 3: "device"},
                world_resolution_ns=state["resolution_ns"],
                world_deadline_ns=self.world_deadline_ns,
            )
            gateways.product_time = lambda: calendar.epoch_ns + calendar.now_ns

            @asynccontextmanager
            async def product_operation():
                calendar.require_business_open()
                async with calendar.operation("product-http:" + uuid4().hex):
                    calendar.require_business_open()
                    yield

            gateways.product_operation = product_operation
            await gateways.start()
            guest = NativeGuest(prepared, calendar, network=network)
            guest.gateways = gateways
            await guest.start(
                memory_mb=self.memory_mb,
                bootstrap_timeout=self.bootstrap_timeout,
                desktop_locale=self.desktop_locale,
                desktop_timezone=self.desktop_timezone,
            )
            return guest
        except BaseException as error:
            from .channel import complete_transaction

            # Preserve the first startup error. A failed guest close must not
            # skip the other owned resources or replace the original failure.
            for name, resource in (
                ("guest", guest), ("gateways", gateways), ("network", network)
            ):
                if resource is None:
                    continue
                try:
                    await complete_transaction(resource.close())
                except BaseException as close_error:
                    error.add_note(
                        f"Native provider {name} cleanup failed: "
                        f"{type(close_error).__name__}"
                    )
            raise
