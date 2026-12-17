"""Explicit current-data profiles for generated test worlds, never runtime defaults."""

from pathlib import Path
import json
from lifeworld.domain.world_data import WorldDataSystem


def install_model_data(world):
    if not world.ctx.has_system("world_data"):
        world.register_system(WorldDataSystem(world.ctx))
    root = Path(__file__).resolve().parents[2]
    declaration = json.loads(
        (root / "packages/world-data/xihe-minitown/1.3.0/dynamics.json").read_text()
    )
    world.get_system("world_data").install_models(declaration["profiles"]["mechanisms"])
