"""Server entrypoint (P0.3) — load a world, then serve it over MCP/stdio.

This is what a Harbor task container runs. It always loads the selected six
package topology from a Task Package (or compiled Engine Bundle). It can then
restore a frozen world from a snapshot (``--snapshot state.db|state.json``),
giving deterministic, reproducible benchmark runs.

After the world is ready it starts the MCP stdio server. A ``--dump-tools`` flag
prints the tool catalog and exits (handy for CI / sanity checks).

Usage:
    python3 -m lifeworld.server.entrypoint --task-package /task/lifeworld-engine
    python3 -m lifeworld.server.entrypoint --task-package /task/lifeworld-engine --snapshot /task/state.db
    python3 -m lifeworld.server.entrypoint --task-package /task/lifeworld-engine --dump-tools
"""

from __future__ import annotations

import argparse
import os
import json
import sys
from pathlib import Path

# Allow running as a script (python path/to/entrypoint.py) as well as -m.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from lifeworld.core.storage import (  # noqa: E402
    load_json,
    load_sqlite_snapshot,
)
from lifeworld.server.mcp_server import MCPServer  # noqa: E402
from lifeworld.server.service import WorldMCPService  # noqa: E402
from lifeworld.task_package import build_task_world, load_task_runtime  # noqa: E402


def load_world(
    task_package_path: str | None,
    snapshot_path: str | None,
    seed: int,
    user: str | None,
):
    """Load the declared six-package topology, then optionally restore state.

    ``seed`` and ``user`` remain positional for callers of the old helper, but
    the Task Package is now authoritative for both world seed and persona.
    Requiring the package in snapshot mode prevents silently rebuilding a
    different undeclared world topology.
    """
    del seed, user
    if not task_package_path:
        raise SystemExit("must provide --task-package or set LIFEWORLD_TASK_PACKAGE")
    task_package = load_task_runtime(task_package_path)
    world = build_task_world(task_package)
    if snapshot_path:
        snap_path = Path(snapshot_path)
        state = (
            load_sqlite_snapshot(snap_path)
            if snap_path.suffix == ".db"
            else load_json(snap_path)
        )
        world.restore(state)
    return world, task_package.persona.persona_id


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="LifeWorld MCP server entrypoint")
    ap.add_argument(
        "--task-package",
        default=None,
        help="Task Package or compiled Engine Bundle root (defaults to LIFEWORLD_TASK_PACKAGE)",
    )
    # Keep a clear migration error for operators using the pre-v0.9 flag.
    ap.add_argument("--persona", help=argparse.SUPPRESS)
    ap.add_argument("--snapshot", help="snapshot .db/.json to restore a world")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--user", help="acting user id (for snapshot mode)")
    ap.add_argument(
        "--dump-tools",
        action="store_true",
        help="print the tool catalog as JSON and exit",
    )
    args = ap.parse_args(argv)

    task_package_path = (
        args.task_package or os.environ.get("LIFEWORLD_TASK_PACKAGE", "").strip()
    )
    if args.persona:
        raise SystemExit("--persona is no longer supported; use --task-package")
    world, persona_id = load_world(
        task_package_path, args.snapshot, args.seed, args.user
    )
    for app in world.apps.values():
        app.set_user(persona_id)

    service = WorldMCPService(world)

    if args.dump_tools:
        print(
            json.dumps(
                {"world": service.describe(), "tools": service.list_tools()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    # stderr banner so operators see readiness without polluting the JSON-RPC
    # stdout channel.
    print(
        f"[lifeworld] ready: user={persona_id} "
        f"apps={len(world.apps)} tools={len(service.tool_names())} "
        f"at={world.clock.iso()}",
        file=sys.stderr,
        flush=True,
    )

    MCPServer(service).serve_stdio()


if __name__ == "__main__":
    main()
