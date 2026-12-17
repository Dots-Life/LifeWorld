from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import struct
import xml.etree.ElementTree as ET

from harbor.environments.lifeworld.desktop_appearance import (
    _clean_panel1_plugin_ids,
    reset_desktop_icon_layout,
    write_minimal_wallpaper,
)
from harbor.environments.lifeworld.guest_runtime import CuaGuestRuntime


def test_write_minimal_wallpaper_produces_clean_1280x720_png(tmp_path):
    target = tmp_path / "bg/desktop-wallpaper.png"
    out = write_minimal_wallpaper(target)
    assert out == target and out.is_file()
    raw = out.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", raw[16:24])
    assert (width, height) == (1280, 720)


def test_clean_panel1_plugin_ids_drops_clutter_and_keeps_clock_margin():
    plugin_types = {
        1: "applicationsmenu",
        2: "tasklist",
        3: "separator",
        4: "pager",
        5: "separator",
        6: "systray",
        9: "power-manager-plugin",
        10: "notification-plugin",
        11: "separator",
        12: "clock",
        13: "separator",
        14: "actions",
    }
    current = [1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14]
    kept, tasklists = _clean_panel1_plugin_ids(current, plugin_types)
    assert kept == [1, 2, 3, 6, 10, 11, 12, 13]
    assert tasklists == [2]


def test_cua_guest_runtime_configures_desktop_before_browser_prewarm():
    calls: list[str] = []

    class FakeEnv:
        async def _configure_desktop_appearance(self):
            calls.append("appearance")

        async def _prewarm_browser(self):
            calls.append("prewarm")

    asyncio.run(CuaGuestRuntime().present_to_agent(FakeEnv()))
    assert calls == ["appearance", "prewarm"]


def test_assemble_image_panel_and_desktop_defaults(tmp_path):
    repo_root = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location(
        "assemble_image",
        repo_root / "guest/image/assemble_image.py",
    )
    import sys

    sys.path.insert(0, str(repo_root / "guest/image"))
    try:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)

    src = tmp_path / "default.xml"
    src.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-panel" version="1.0">
  <property name="panels" type="array">
    <value type="int" value="1"/>
    <value type="int" value="2"/>
    <property name="panel-1" type="empty">
      <property name="size" type="uint" value="26"/>
      <property name="plugin-ids" type="array">
        <value type="int" value="1"/>
        <value type="int" value="2"/>
        <value type="int" value="4"/>
        <value type="int" value="7"/>
        <value type="int" value="12"/>
        <value type="int" value="14"/>
      </property>
    </property>
    <property name="panel-2" type="empty">
      <property name="autohide-behavior" type="uint" value="1"/>
    </property>
  </property>
  <property name="plugins" type="empty">
    <property name="plugin-1" type="string" value="applicationsmenu"/>
    <property name="plugin-2" type="string" value="tasklist"/>
    <property name="plugin-4" type="string" value="pager"/>
    <property name="plugin-7" type="string" value="pulseaudio"/>
    <property name="plugin-12" type="string" value="clock"/>
    <property name="plugin-14" type="string" value="actions"/>
  </property>
</channel>
""",
        encoding="utf-8",
    )
    xfconf = tmp_path / "xfce-perchannel-xml"
    home = tmp_path / "home"
    mod.install_desktop_panel(src, xfconf / "xfce4-panel.xml")
    mod.install_desktop_defaults(xfconf, home=home)

    panel_tree = ET.parse(xfconf / "xfce4-panel.xml")
    assert panel_tree.find("./property[@name='panels']/property[@name='panel-2']") is None
    panel_vals = [v.get("value") for v in panel_tree.findall("./property[@name='panels']/value")]
    assert panel_vals == ["1"]
    p1_ids = [
        v.get("value")
        for v in panel_tree.findall("./property[@name='panels']/property[@name='panel-1']/property[@name='plugin-ids']/value")
    ]
    assert p1_ids == ["1", "2", "12"]
    tasklist = panel_tree.find("./property[@name='plugins']/property[@name='plugin-2']")
    assert tasklist.find("./property[@name='show-handle']").get("value") == "false"
    assert tasklist.find("./property[@name='flat-buttons']").get("value") == "true"

    xfwm4_tree = ET.parse(xfconf / "xfwm4.xml")
    assert xfwm4_tree.find("./property[@name='general']/property[@name='use_compositing']").get("value") == "false"
    xfd_tree = ET.parse(xfconf / "xfce4-desktop.xml")
    assert xfd_tree.find("./property[@name='desktop-icons']/property[@name='file-icons']/property[@name='show-filesystem']").get("value") == "false"
    assert xfd_tree.find("./property[@name='desktop-icons']/property[@name='file-icons']/property[@name='show-home']").get("value") == "true"
    xset_tree = ET.parse(xfconf / "xsettings.xml")
    assert xset_tree.find("./property[@name='Net']/property[@name='IconThemeName']").get("value") == "Humanity"
    assert not (home / ".config/gtk-3.0/gtk.css").exists()


def test_desktop_icon_layout_reset(tmp_path):
    cfg = tmp_path / ".config/xfce4/desktop"
    cfg.mkdir(parents=True)
    (cfg / "icons.screen0-1264x690.rc").write_text("[Home]\nrow=1\ncol=0\n")
    (cfg / "icons.screen0-1280x720.rc").write_text("[Home]\nrow=1\ncol=0\n")
    assert reset_desktop_icon_layout(tmp_path) == 2
    assert list(cfg.glob("icons.screen*.rc")) == []


def test_apply_desktop_appearance_skips_xfdesktop_reload_when_not_running(
    tmp_path, monkeypatch
):
    from harbor.environments.lifeworld import desktop_appearance as mod

    actions: list[list[str]] = []

    monkeypatch.setattr(mod, "_session_env", lambda: (tmp_path, {"DISPLAY": ":0"}))
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        mod,
        "_xfconf",
        lambda args, env, check=False: mod.subprocess.CompletedProcess(
            args, 0, stdout="", stderr=""
        ),
    )
    monkeypatch.setattr(mod, "_process_running", lambda name: name == "xfce4-panel")
    monkeypatch.setattr(
        mod,
        "_run_desktop_action",
        lambda argv, env, timeout=8.0: actions.append(list(argv)),
    )
    monkeypatch.setattr(mod.time, "sleep", lambda _sec: None)

    mod.apply_desktop_appearance()

    assert ["xfce4-panel", "-r"] in actions
    assert not any(cmd[0] == "xfdesktop" for cmd in actions)


def test_run_desktop_action_handles_timeout_without_raising(monkeypatch):
    from harbor.environments.lifeworld import desktop_appearance as mod

    def fake_run(argv, **kwargs):
        assert kwargs["stdin"] is mod.subprocess.DEVNULL
        assert kwargs["stdout"] is mod.subprocess.DEVNULL
        assert kwargs["stderr"] is mod.subprocess.DEVNULL
        raise mod.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    mod._run_desktop_action(["xfdesktop", "--reload"], {}, timeout=2.0)
