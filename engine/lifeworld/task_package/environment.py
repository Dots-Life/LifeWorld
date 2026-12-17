"""The shared, task-independent installed environment and its sealed assets."""

from __future__ import annotations

import shutil
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from lifeworld.apps.kernel_protocol import AppPermissionProfile
from lifeworld.apps.package_schema import AppPackageError, AppPackageManifest
from lifeworld.worldgen import Persona

from .agent_filesystem import AgentFilesystemPlan


def _profile_dict(profile: AppPermissionProfile) -> dict[str, Any]:
    return {
        "app_id": profile.app_id,
        "kernel": [asdict(row) for row in profile.kernel],
        "peers": [asdict(row) for row in profile.peers],
    }


@dataclass(frozen=True)
class ResolvedAppInstallation:
    package: AppPackageManifest
    permissions: AppPermissionProfile
    initial_state: dict[str, Any]
    interfaces: tuple[str, ...]
    binding: dict[str, Any] = field(default_factory=dict)
    gui_client: dict[str, Any] = field(default_factory=dict)
    # I-19: whether a protected website starts signed in in the browser.
    signed_in: bool = True

    def lock_dict(self) -> dict[str, Any]:
        return {
            **({"signed_in": False} if not self.signed_in else {}),
            "app_id": self.package.app_id,
            "version": self.package.version,
            "content_digest": self.package.content_digest,
            "app_kernel_protocol_id": self.package.app_kernel_protocol_id,
            "runtime_kind": self.package.runtime.kind,
            "interfaces": list(self.interfaces),
            "gui_client": deepcopy(self.gui_client),
            "permissions": _profile_dict(self.permissions),
            "binding": deepcopy(self.binding),
        }


@dataclass(frozen=True, kw_only=True)
class ResolvedEnvironment:
    root: Path
    release_id: str
    version: str
    metadata: dict[str, Any]
    persona: Persona
    persona_data: dict[str, Any]
    world: dict[str, Any]
    geography: dict[str, Any]
    world_data: dict[str, Any]
    agent_runtime: dict[str, Any] | None
    agent_filesystem: AgentFilesystemPlan
    desktop: dict[str, Any]
    apps: tuple[ResolvedAppInstallation, ...]
    actors: dict[str, Any]
    data_plan: dict[str, Any]
    organization_processes: tuple[dict[str, Any], ...]
    package_lock: dict[str, Any] = field(default_factory=dict)
    python_plugins: tuple[dict[str, Any], ...] = ()
    base_data_root: Path | None = None
    assembly: dict[str, Any] = field(
        default_factory=lambda: {"references": {}, "instances": []}
    )
    opening: dict[str, Any] | None = None
    native_software: tuple[dict[str, Any], ...] = ()
    geography_packages: tuple[Any, ...] = ()

    def app(self, app_id: str) -> ResolvedAppInstallation:
        for installation in self.apps:
            if installation.package.app_id == app_id:
                return installation
        raise KeyError(app_id)

    def app_interfaces(self) -> dict[str, list[str]]:
        return {row.package.app_id: list(row.interfaces) for row in self.apps}

    def interfaces(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in ("gui", "cli")
            if any(name in row.interfaces for row in self.apps)
            or (name == "cli" and bool(self.native_software))
        )

    def desktop_app_ids(self) -> tuple[str, ...]:
        return tuple(row.package.app_id for row in self.apps if "gui" in row.interfaces)

    def desktop_apps(self, interface: str | None = None) -> list[dict[str, Any]]:
        return [
            {
                "id": installation.package.app_id,
                "name": installation.package.display_name,
                "domain": installation.package.domain,
                "gui_client": deepcopy(installation.gui_client),
            }
            for installation in self.apps
            if interface is None or interface in installation.interfaces
        ]

    def mcp_servers(self) -> list[dict[str, Any]]:
        servers = []
        if "gui" in self.interfaces():
            servers.append(
                {
                    "name": "cua-desktop",
                    "transport": "stdio",
                    "command": "/usr/local/bin/xdg-desktop-bridge",
                    "args": [],
                }
            )
        servers.extend(
            {
                "name": app["domain"],
                "transport": "stdio",
                "command": "/usr/local/bin/app-connector",
                # The public product hostname is already visible in the
                # launcher and browser surface. Passing it explicitly keeps the
                # MCP child independent of the root-only host table, which
                # harnesses with stricter subprocess credential/group handling
                # cannot read.
                "args": [app["id"], "--host", app["domain"]],
            }
            for app in self.desktop_apps("cli")
        )
        return servers

    @property
    def assembly_id(self) -> str:
        raise NotImplementedError

    def engine_fields(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "version": self.version,
            "metadata": deepcopy(self.metadata),
            "persona": self.persona_data,
            "world": self.world,
            "geography": deepcopy(self.geography),
            "desktop": deepcopy(self.desktop),
            "world_data": self.world_data,
            "packages": deepcopy(self.package_lock),
            "actors": self.actors,
            "data_plan": deepcopy(self.data_plan),
            "assembly": deepcopy(self.assembly),
            "opening": deepcopy(self.opening),
            "organization_processes": deepcopy(self.organization_processes),
            "app_interfaces": self.app_interfaces(),
            "python_plugins": [
                {key: value for key, value in row.items() if key != "source_root"}
                for row in self.python_plugins
            ],
            "apps": [
                {
                    **row.package.private_dict(),
                    "permissions": _profile_dict(row.permissions),
                    "initial_state": row.initial_state,
                    "interfaces": list(row.interfaces),
                    "gui_client": deepcopy(row.gui_client),
                    "actor_policies": list(row.package.actor_policies),
                    "binding": deepcopy(row.binding),
                    # Present only for an opt-out, so existing bundles and
                    # their digests are unchanged.
                    **({"signed_in": False} if not row.signed_in else {}),
                }
                for row in self.apps
            ],
        }

    def materialize_assets(self, engine: Path, client: Path) -> None:
        from lifeworld.apps.client_delivery import materialize_client
        from lifeworld.world_data.packs import materialize_world_data

        materialize_world_data(
            self.world_data, engine / "world-data", source_root=self.base_data_root
        )
        for package in self.geography_packages:
            destination = engine / "geography" / package.package_id / package.version
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(
                package.root,
                destination,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        client_root, engine_root = client / "apps", engine / "apps"
        client_root.mkdir(exist_ok=True)
        engine_root.mkdir(exist_ok=True)
        for installation in self.apps:
            destination = client_root / installation.package.app_id
            if destination.exists():
                shutil.rmtree(destination)
            materialize_client(installation, destination)
            if installation.gui_client.get("kind") in {"native", "web_desktop"}:
                artifact_dir = engine / "client-artifacts" / installation.package.app_id
                artifact_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(destination / "client.zip", artifact_dir / "client.zip")
            engine_destination = engine_root / installation.package.app_id
            if engine_destination.exists():
                shutil.rmtree(engine_destination)
            shutil.copytree(
                installation.package.package_root,
                engine_destination,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        for plugin in self.python_plugins:
            if not (engine / "plugins" / plugin["package_id"]).exists():
                shutil.copytree(
                    plugin["source_root"],
                    engine / "plugins" / plugin["package_id"],
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
        self.agent_filesystem.materialize(self.root, client / "filesystem")


def controller_projection(environment: ResolvedEnvironment, filesystem: dict):
    runtime = environment.agent_runtime
    if runtime is None:
        raise AppPackageError("environment has no controller runtime configuration")
    home = PurePosixPath("/home/user")
    return {
        "schema_id": "lifeworld.cua-controller-runtime",
        "agent_runtime": {
            "working_directory": runtime["working_directory"],
            "allow_internet": runtime["allow_internet"],
            "world_deadline_at": runtime.get("world_deadline_at"),
            **(
                {"completion": runtime["completion"]}
                if "completion" in runtime
                else {}
            ),
        },
        "app_interfaces": environment.app_interfaces(),
        "guest_runtime": {
            "user": "user",
            "home_directory": str(home),
            "working_directory": str(home / runtime["working_directory"]),
        },
        "agent_filesystem": filesystem,
        **(
            {"native_software": list(environment.native_software)}
            if environment.native_software
            else {}
        ),
    }
