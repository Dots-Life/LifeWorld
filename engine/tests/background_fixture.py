"""The maintained physical background, without retired application software."""

import json
from datetime import datetime
from pathlib import Path

from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.task_package.content_packages import resolve_content_package
from lifeworld.world_data import normalize_overlay
from lifeworld.world_data.dynamics import merge_world_dynamics
from lifeworld.world_data.materializer import (
    install_world_data_models,
    materialize_world_data_plan,
)
from lifeworld.world_data.packs import resolve_world_data_pack


def build_background_world(persona, *, seed):
    world = register_canonical_systems(
        World(seed=seed, epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"))
    )
    world.ctx.current_user = persona.persona_id
    pack = resolve_world_data_pack("world-data://xihe-minitown@1.3.0")
    root = Path(__file__).resolve().parents[1] / "packages"
    source = json.loads(
        (root / "world/lifeworld-cn/2026.09.1/package.json").read_text()
    )
    overlays = []
    for ref in source["organization_dependencies"]:
        package_id, version = ref.split("://")[1].split("@")
        folder = root / "organization" / package_id / version
        manifest = json.loads((folder / "worldengine.json").read_text())
        metadata = json.loads((folder / manifest["organization"]).read_text())
        if metadata.get("world_overlay"):
            overlays.append(
                normalize_overlay(
                    json.loads((folder / metadata["world_overlay"]).read_text()),
                    expected_scope="organization",
                )
            )
    plan = {
        "base_packs": [{"ref": pack.reference, "content_digest": pack.content_digest}],
        "organization_overlays": overlays,
    }
    install_world_data_models(world, plan)
    geography = resolve_content_package(
        "geography://xihe-minitown@1.3.0", expected_kind="geography"
    )
    world.get_system("geography").install(
        geography.component("geography", required=True)
    )
    dynamics, _ = materialize_world_data_plan(world, plan, task_id="background-fixture")
    declaration, _ = merge_world_dynamics(dynamics)
    world.get_system("simulation").configure(declaration)
    return world
