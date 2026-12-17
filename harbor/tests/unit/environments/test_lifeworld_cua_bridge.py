import json
import re
import shutil
from pathlib import Path

import pytest


BRIDGE_ROOT = (
    Path(__file__).resolve().parents[3] / "adapters" / "lifeworld" / "cua_mcp_server"
)


def test_bridge_has_no_wait_tool_and_rejects_empty_key_lists():
    source = (BRIDGE_ROOT / "src" / "index.js").read_text()

    tool_names = re.findall(r'server\.tool\(\s*"([^"]+)"', source)

    assert "wait" not in tool_names
    assert "wait" not in _tool_list_names(source)
    assert source.count("z.array(z.string()).min(1)") == 4
    assert ".positive().max(10)" in source
    assert "save_path" not in source
    assert 'sendCommand("write_bytes"' not in source
    assert 'sendCommand("directory_exists"' not in source


def test_task_template_uses_sealed_bridge():
    template = (
        Path(__file__).resolve().parents[3]
        / "adapters"
        / "lifeworld"
        / "template"
        / "task.toml"
    ).read_text()

    assert 'command = "/usr/local/bin/xdg-desktop-bridge"' in template
    assert "args = []" in template
    assert "/home/user/cua_mcp_server/" not in template


def _tool_list_names(source: str) -> list[str]:
    match = re.search(r"const TOOL_NAMES = \[(.*?)\];", source, re.DOTALL)
    assert match is not None
    return re.findall(r'"([^"\n]+)"', match.group(1))


def test_bridge_uses_screenshot_pixel_coordinates():
    source = (BRIDGE_ROOT / "src" / "index.js").read_text()
    viewport = (BRIDGE_ROOT / "src" / "screenshot-viewport.js").read_text()

    assert 'process.env.DESKTOP_SCREENSHOT_DELAY_MS || "200"' in source
    assert "await delay(remaining)" in source
    assert "client.lastInputAt" in source
    assert "actual current state" in source
    assert "desktop_screenshot_latency" in source
    assert "capture_ms" in source and "resize_ms" in source
    assert "normalized to [0, 1000]" not in source
    assert "viewport.toScreen(coordinate)" in source
    assert "VIEWPORT_WIDTH = 1280" in viewport
    assert "VIEWPORT_HEIGHT = 720" in viewport
    assert "/usr/bin/convert" in viewport
    assert "size.width - 1" in viewport


def test_bridge_installs_scaled_viewport_and_xdotool_keyboard():
    install = (BRIDGE_ROOT / "install.sh").read_text()
    source = (BRIDGE_ROOT / "src" / "index.js").read_text()
    viewport = (BRIDGE_ROOT / "src" / "screenshot-viewport.js").read_text()

    assert "cua-computer-server.override.conf" not in install
    assert "useradd --system" not in install
    assert "/usr/local/bin/xdg-desktop-bridge" in install
    assert "execv(" in (BRIDGE_ROOT / "desktop_control_mcp.c").read_text()
    assert "/usr/bin/convert" in viewport
    assert "/src/*.js" in install
    assert (BRIDGE_ROOT / "src/xdotool-keyboard.js").is_file()
    assert "new XdotoolKeyboard(client)" in source
    assert 'sendCommand("type_text"' not in source


@pytest.mark.skipif(
    shutil.which("node") is None, reason="requires node on PATH to run the bridge"
)
def test_the_frozen_catalog_matches_what_the_bridge_actually_serves():
    """The contract and the implementation must not drift apart.

    The environment refuses any bridge whose tool list differs from the frozen
    catalog, so if the bridge itself gained or lost an action without the catalog
    following, every graphical trial would fail to start. Better to catch that
    here than at the moment a run is provisioned.
    """
    import subprocess

    from harbor.environments.lifeworld.environment import DESKTOP_ACTION_CATALOG

    result = subprocess.run(
        ["node", str(BRIDGE_ROOT / "src" / "index.js"), "--list-tools"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert set(json.loads(result.stdout)) == DESKTOP_ACTION_CATALOG


def test_the_desktop_offers_no_way_to_wait():
    """Fail-closed counter-case: a bridge-level wait would be a second clock.

    Simulated time advances only through ordinary sleep in the guest, which the
    controller wraps. An action that waited inside the bridge would move the
    agent forward without the world knowing, and two clocks disagree.
    """
    from harbor.environments.lifeworld.environment import DESKTOP_ACTION_CATALOG

    for forbidden in ("wait", "sleep", "advance", "pause", "delay"):
        assert forbidden not in DESKTOP_ACTION_CATALOG
