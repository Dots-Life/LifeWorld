"""Trusted offline development CLI; never an evaluated agent's runtime entry.

Each App is a top-level subcommand (e.g. ``andun search --category 重疾险``).
System commands: ``notify``, ``worldtime``.

Time model:
- No tool call advances the clock. A booking takes as long as tapping a button;
  the days of underwriting it kicks off live on the PendingAction it files.
- Each CLI invocation: load state → sync the clock → execute → save state.
- This CLI runs the world in frozen mode (one process per command, so there is
  no wall clock to track between invocations). The HTTP engine — what the
  benchmark actually runs — uses wall mode. See core.clock.

Notification model:
- Push notifications written to ``~/.notifications/`` as files.
- ``notify`` command reads them. ``notify --unread`` filters.
- Silent updates only appear when querying the App.

State is file-backed: each invocation loads the world from a state file,
executes one operation, and saves it back (no daemon needed).

Environment variables for explicit development runs:
    LIFEWORLD_TASK_PACKAGE source Task Package or compiled Engine Bundle root
    LIFEWORLD_DEV_SNAPSHOT  required path to a complete development snapshot
    LIFEWORLD_NOTIF_DIR notification directory (default ~/.notifications)
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lifeworld.core.storage import load_json, save_json
from lifeworld.server.service import ToolError, WorldMCPService
from lifeworld.task_package import build_task_world, load_task_runtime




def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _load():
    task_package_path = _env("LIFEWORLD_TASK_PACKAGE", "").strip()
    if not task_package_path:
        raise SystemExit(
            "LIFEWORLD_TASK_PACKAGE is required; provide a Task Package or "
            "compiled Engine Bundle."
        )
    snapshot_path = _env("LIFEWORLD_DEV_SNAPSHOT", "").strip()
    if not snapshot_path:
        raise SystemExit("LIFEWORLD_DEV_SNAPSHOT is required for the offline development CLI")
    state_path = Path(snapshot_path)

    task_package = load_task_runtime(task_package_path)
    world = build_task_world(task_package)
    persona = task_package.persona

    if state_path.exists():
        world.restore(load_json(state_path))

    for app in world.apps.values():
        app.set_user(persona.persona_id)

    svc = WorldMCPService(world)
    return world, svc, persona.persona_id, state_path


def _save(world, state_path: Path) -> None:
    save_json(world.snapshot(), state_path)
    from .server.notification_files import export_notifications
    export_notifications(world.get_system("communication"),
        _env("LIFEWORLD_NOTIF_DIR", os.path.expanduser("~/.notifications")), world.ctx.current_user)


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _parse_flags(args: list[str]) -> dict:
    """Parse --flag value pairs into a dict."""
    result = {}
    i = 0
    while i < len(args):
        if args[i].startswith("--"):
            key = args[i][2:].replace("-", "_")
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                val = args[i + 1]
                try:
                    result[key] = json.loads(val)
                except json.JSONDecodeError:
                    result[key] = val
                i += 2
            else:
                result[key] = True
                i += 1
        else:
            i += 1
    return result


def cmd_app_tool(app_id: str, method: str, args: list[str]) -> None:
    """Run an App tool: ``andun search --category 重疾险``."""
    world, svc, uid, state_path = _load()
    flags = _parse_flags(args)
    tool_name = f"{app_id}.{method}"

    try:
        result = svc.call_tool(tool_name, flags)
    except ToolError as e:
        _print({"error": str(e)})
        sys.exit(2)

    if isinstance(result, dict):
        result["_world_time"] = world.clock.iso()


    _save(world, state_path)
    _print(result)


def cmd_notify(args: list[str]) -> None:
    """Show push notifications."""
    world, _, uid, _ = _load()
    flags = _parse_flags(args)
    comms = world.get_system("communication")
    msgs = comms.get_notifications(uid, unread_only=flags.get("unread", False))
    _print(msgs)


def cmd_worldtime(args: list[str]) -> None:
    """Show current world time and pending async actions."""
    world, _, uid, state_path = _load()
    pending = world.async_queue.all_pending()
    _print({
        "world_time": world.clock.iso(),
        "pending_actions": [
            {"ref": a.ref, "description": a.description,
             "resolve_at": world.clock.iso_at(a.resolve_at_sec),
             "remaining_hours": round(
                 max(0, a.resolve_at_sec - world.clock.seconds()) / 3600, 1)}
            for a in pending
        ],
    })


def cmd_help(app_map: dict) -> None:
    """Print available commands."""
    print("可用 App 命令:")
    for cmd, (app_id, desc) in sorted(app_map.items()):
        print(f"  {cmd:<12} {desc}")
    print("\n系统命令:")
    print("  notify       查看推送通知 (--unread 只看未读)")
    print("  worldtime    查看当前世界时间")
    print("\n用法示例:")
    print("  andun search --category 重疾险")
    print("  andun apply --product_id INS003")
    print("  andun track --ref APP-0001")
    print("  dxbank balance")
    print("  notify --unread")


# App ID → (command name, description)
APP_MAP = {
    "lxq": ("travel", "旅途星球 — 酒店/机票/景点"),
    "andun": ("insurance", "安盾 — 保险产品/投保/理赔"),
    "kangyo": ("medical", "康佑 — 找医生/挂号/缴费"),
    "dxbank": ("bank", "鼎信银行 — 余额/交易/转账"),
    "youxuan": ("shop", "优选 — 电商/比价/下单"),
    "xiaoji": ("ugc", "小记 — 笔记/评价/攻略"),
    "xunlu": ("maps", "寻路 — 地图/路线/路况"),
    "qiantong": ("visa", "签通 — 签证/预约/材料"),
    "shimin": ("gov", "市民通 — 政务/医保/政策"),
    "zaojia": ("reno", "造家 — 装修/设计/施工"),
    "wdgj": ("docs", "文档管家 — 文件/搜索/归档"),
    "jida": ("taxi", "即达 — 打车/预估"),
    "youxiang": ("food", "悠享 — 外卖/餐厅"),
    "buyi": ("fabric", "布易 — 面料采购/寄样"),
    "yungong": ("factory", "云工厂 — 工厂询价/打版"),
    "guangying": ("studio", "光影 — 模特/摄影/场地"),
}


def main(argv: list[str] | None = None) -> None:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv or argv[0] in ("--help", "-h", "help"):
        cmd_help(APP_MAP)
        return

    cmd = argv[0]

    if cmd == "notify":
        cmd_notify(argv[1:])
    elif cmd == "worldtime":
        cmd_worldtime(argv[1:])
    elif cmd in APP_MAP:
        app_id = APP_MAP[cmd][0]
        if len(argv) < 2 or argv[1] in ("--help", "-h"):
            _show_app_help(cmd, app_id)
            return
        # Convert method from kebab-case to snake_case.
        method = argv[1].replace("-", "_")
        cmd_app_tool(app_id, method, argv[2:])
    elif cmd == "inbox":
        cmd_notify(argv[1:])
    else:
        print(f"未知命令: {cmd}", file=sys.stderr)
        print("输入 --help 查看可用命令", file=sys.stderr)
        sys.exit(1)


def _show_app_help(cmd: str, app_id: str) -> None:
    world, svc, _, _ = _load()
    app_tools = [t for t in svc.list_tools() if t["name"].startswith(f"{app_id}.")]
    desc = APP_MAP[cmd][1]
    print(f"{desc}\n")
    print(f"用法: {cmd} <命令> [参数]\n")
    print("可用命令:")
    for t in app_tools:
        method = t["name"].split(".", 1)[1].replace("_", "-")
        print(f"  {method:<24} {t['description']}")
    print(f"\n示例: {cmd} {app_tools[0]['name'].split('.')[1].replace('_','-')} --help")


if __name__ == "__main__":
    main()
