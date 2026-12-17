"""Controller-side export of simulated in-world money spent after handoff.

The Engine owns the projection (``lifeworld.verifier.world_money``); the
controller only feeds it the frozen owner snapshot and the task's installed
package manifests, then publishes ``<trial>/world-money.json``. This is world
money, never model spend, and it never affects scoring or verification.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import tempfile

FILENAME = "world-money.json"


def build_world_money(snapshot: dict, *, plugin_roots=(), trial=None) -> dict:
    from lifeworld.verifier.world_money import compute_world_money, load_declarations

    return compute_world_money(snapshot, load_declarations(plugin_roots), trial=trial)


def _publish(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix="." + path.name + ".", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def export_world_money(
    snapshot_path: Path,
    trial_dir: Path,
    environment_dir: Path | None,
    trial: str | None,
    logger: logging.Logger | None = None,
) -> Path | None:
    """Best effort: a failure is logged and leaves no (partial) document."""
    try:
        snapshot = json.loads(Path(snapshot_path).read_bytes())
        roots = (
            [Path(environment_dir) / "lifeworld-engine" / "plugins"]
            if environment_dir is not None
            else []
        )
        document = build_world_money(snapshot, plugin_roots=roots, trial=trial)
        path = Path(trial_dir) / FILENAME
        _publish(path, document)
        return path
    except Exception as error:  # noqa: BLE001 - never block evidence capture
        (logger or logging.getLogger(__name__)).warning(
            "could not export LifeWorld world money: %s", error
        )
        return None
