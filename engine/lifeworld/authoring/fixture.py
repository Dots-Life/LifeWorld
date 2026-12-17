"""Explicit development fixtures; never selected by a formal Task runtime."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ..apps.declarative import DeclarativeApp, DeclarativeRuntimeContext
from ..apps.kernel_protocol import KernelPort
from ..apps.package_schema import (
    AppPackageError,
    load_app_package,
    permission_profile_from_dict,
    validate_permission_subset,
)
from ..assembly import register_canonical_systems
from ..core.events import ENGINE_VERSION
from ..core.world import World
from ..server.service import WorldMCPService
from ..world_data.dynamics import merge_world_dynamics
from ..world_data.materializer import finalize_world_build, materialize_world_data_plan
from ..world_data.plan import resolve_world_data_plan
from .schema import AuthoringError, validate_value


def read_json(path):
    path = Path(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthoringError("invalid_json_file", str(path), str(exc)) from exc
    if type(value) is not dict:
        raise AuthoringError("invalid_json_file", str(path), "expected a JSON object")
    return value


def owned(root, relative):
    if type(relative) is not str or not relative or Path(relative).is_absolute():
        raise AuthoringError("invalid_owned_path", str(root), "relative path required")
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.exists():
        raise AuthoringError(
            "invalid_owned_path",
            str(path),
            "path is outside fixture root or unavailable",
        )
    return path


def build_fixture(path):
    path = Path(path).resolve()
    value = read_json(path)
    required = {
        "schema_id",
        "engine_version",
        "epoch",
        "seed",
        "user",
        "base_packs",
        "overlays",
        "processes",
        "apps",
    }
    if (
        set(value) != required
        or value["schema_id"] != "lifeworld.author-fixture"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise AuthoringError(
            "invalid_fixture", str(path), "current author fixture contract required"
        )
    if (
        type(value["seed"]) is not int
        or type(value["user"]) is not dict
        or set(value["user"]) != {"id", "name"}
    ):
        raise AuthoringError(
            "invalid_fixture", str(path), "integer seed and user {id,name} required"
        )
    for field in ("apps", "overlays", "processes", "base_packs"):
        if type(value[field]) is not list:
            raise AuthoringError("invalid_fixture", field, "array required")
    epoch = datetime.fromisoformat(value["epoch"])
    if epoch.tzinfo is None:
        raise AuthoringError("invalid_fixture", "epoch", "timezone required")
    world = register_canonical_systems(World(seed=value["seed"], epoch=epoch))
    world.ctx.current_user, world.ctx.current_user_name = (
        value["user"]["id"],
        value["user"]["name"],
    )
    overlays = [read_json(owned(path.parent, item)) for item in value["overlays"]]
    plan = resolve_world_data_plan(
        {
            "schema_id": "lifeworld.world-data-plan",
            "engine_version": ENGINE_VERSION,
            "base_packs": value["base_packs"],
        },
        persona_overlay=None,
        task_overlay=None,
        organization_overlays=overlays,
        allow_empty_base_packs=True,
    )
    layers, data = materialize_world_data_plan(world, plan, task_id="author-preview")
    dynamics, manifest = merge_world_dynamics(layers)
    world.get_system("simulation").configure(dynamics)
    finalize_world_build(
        world,
        task_id="author-preview",
        plan_digest=plan["content_digest"],
        data_layers=data,
        dynamics_layers=manifest,
        dynamics_declaration=dynamics,
    )
    world.get_system("organization_processes").configure(
        [read_json(owned(path.parent, item)) for item in value["processes"]]
    )
    for row in value["apps"]:
        if type(row) is not dict or set(row) != {
            "path",
            "binding",
            "grants",
            "initial_state",
        }:
            raise AuthoringError(
                "invalid_fixture_app",
                str(path),
                "declare path, binding, grants and initial_state",
            )
        package = load_app_package(owned(path.parent, row["path"]))
        if package.runtime.kind != "declarative":
            raise AppPackageError("author fixture Apps must use declarative runtime")
        permissions = permission_profile_from_dict(package.app_id, row["grants"])
        validate_permission_subset(permissions, package.requested_permissions)
        binding = row["binding"]
        if (
            type(binding) is not dict
            or set(binding)
            != {
                "mode",
                "operator_ref",
                "institution_refs",
                "provider_scope",
                "configuration",
            }
            or binding["mode"] != package.operating_model
        ):
            raise AuthoringError(
                "invalid_binding",
                package.app_id,
                "explicit binding with matching operating model required",
            )
        operator = binding["operator_ref"]
        if (package.operating_model == "provider_portal" and not operator) or (
            operator and not world.get_system("organizations").get(operator)
        ):
            raise AuthoringError(
                "unknown_operator",
                package.app_id,
                "operator must exist in fixture data",
            )
        validate_value(
            binding["configuration"],
            package.configuration_schema,
            path="binding/configuration",
        )
        port = KernelPort(
            world.kernel, permissions, value["user"]["id"], binding=binding
        )
        app = DeclarativeApp(
            DeclarativeRuntimeContext(world.clock, port), package, row["initial_state"]
        )
        app._permission_profile, app._organization_binding = permissions, binding
        app.set_user(value["user"]["id"])
        world.register_app(app)
    world.get_system("organizations").validate_channels(check_installations=True)
    return world, WorldMCPService(world)
