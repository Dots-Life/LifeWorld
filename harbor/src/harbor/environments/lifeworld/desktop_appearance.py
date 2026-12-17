"""Configure a clean, artifact-free Xfce desktop inside the native Xvfb guest.

Addresses four rendering and realism issues on GPU-less 24-bit Xvfb sessions:
1. Disables xfwm4 software compositing and dock/frame shadows so auto-repainting
   panels and windows never leave alpha/shadow ghosting or stale damage strips.
2. Replaces the dual-panel default (with an auto-hiding bottom dock that smears
   during hide animations) with one crisp top panel, hiding the overlapping
   tasklist drag handle, unused 4-workspace pager, and clipped ``user`` actions
   menu while leaving breathing room after the clock.
3. Installs a clean minimal gradient wallpaper (replacing ``xfce-verticals.png``
   with its vertical bands and large white mascot) and hides dark low-contrast
   virtual ``File System`` / ``Home`` icons.
4. Tunes desktop icon sizing and label font size so ordinary application names
   do not orphan single trailing letters onto a second line.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import pwd
import re
import shutil
import struct
import subprocess
import sys
import time
import zlib


WALLPAPER_WIDTH = 1280
WALLPAPER_HEIGHT = 720
WALLPAPER_REL = ".local/share/backgrounds/desktop-wallpaper.png"

_REMOVED_PANEL_PLUGINS = frozenset(
    {"pager", "actions", "pulseaudio", "power-manager-plugin"}
)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _sample_sky_rgb(u: float, v: float) -> tuple[int, int, int]:
    """Calm minimal twilight-slate gradient with a subtle ambient horizon glow."""
    stops = (
        (0.00, (27, 53, 84)),
        (0.45, (44, 91, 124)),
        (0.78, (36, 71, 102)),
        (1.00, (23, 39, 59)),
    )
    r, g, b = stops[-1][1]
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if v <= p1:
            t = 0.0 if p1 <= p0 else max(0.0, min(1.0, (v - p0) / (p1 - p0)))
            r = _lerp(c0[0], c1[0], t)
            g = _lerp(c0[1], c1[1], t)
            b = _lerp(c0[2], c1[2], t)
            break
    dx = (u - 0.68) * 1.15
    dy = (v - 0.36) * 0.90
    dist = math.hypot(dx, dy)
    glow = max(0.0, 1.0 - dist / 0.68)
    glow = glow * glow * (3.0 - 2.0 * glow)
    r = min(255, max(0, int(round(r + 24.0 * glow))))
    g = min(255, max(0, int(round(g + 38.0 * glow))))
    b = min(255, max(0, int(round(b + 42.0 * glow))))
    return r, g, b


def write_minimal_wallpaper(
    path: Path, *, width: int = WALLPAPER_WIDTH, height: int = WALLPAPER_HEIGHT
) -> Path:
    """Write a smooth minimal 1280x720 PNG wallpaper without stripes or mascots."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.png")
    try:
        from PIL import Image

        small_w, small_h = 320, 180
        buf = bytearray(small_w * small_h * 3)
        pos = 0
        for y in range(small_h):
            v = y / max(1, small_h - 1)
            for x in range(small_w):
                u = x / max(1, small_w - 1)
                r, g, b = _sample_sky_rgb(u, v)
                buf[pos] = r
                buf[pos + 1] = g
                buf[pos + 2] = b
                pos += 3
        img = Image.frombytes("RGB", (small_w, small_h), bytes(buf))
        resample = getattr(getattr(Image, "Resampling", Image), "BICUBIC")
        img = img.resize((width, height), resample)
        img.save(tmp, format="PNG", compress_level=6)
    except Exception:
        # Pure-stdlib smooth vertical fallback if Pillow is unavailable.
        rows = bytearray()
        for y in range(height):
            v = y / max(1, height - 1)
            r, g, b = _sample_sky_rgb(0.5, v)
            rows.append(0)  # filter byte
            rows.extend(bytes((r, g, b)) * width)
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        idat = zlib.compress(bytes(rows), level=6)
        png = (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", idat)
            + _png_chunk(b"IEND", b"")
        )
        tmp.write_bytes(png)
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    return path


def _session_env() -> tuple[Path, dict[str, str]]:
    uid = os.getuid()
    home = Path(pwd.getpwuid(uid).pw_dir)
    env = dict(os.environ)
    env.setdefault("HOME", str(home))
    env.setdefault("DISPLAY", ":0")
    env.setdefault("XAUTHORITY", str(home / ".Xauthority"))
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return home, env


def _xfconf(args: list[str], env: dict[str, str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["xfconf-query", *args],
        env=env,
        capture_output=True,
        text=True,
        check=check,
        timeout=10,
    )


def _process_running(name: str) -> bool:
    try:
        probe = subprocess.run(
            ["pgrep", "-u", str(os.getuid()), "-x", name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def _run_desktop_action(
    argv: list[str], env: dict[str, str], *, timeout: float = 8.0
) -> None:
    """Run an Xfce desktop control command without hanging on inherited stdio pipes."""
    try:
        subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        pass


def _xfconf_set(
    channel: str, prop: str, typ: str, value: str, env: dict[str, str]
) -> None:
    res = _xfconf(["-c", channel, "-p", prop, "-n", "-t", typ, "-s", value], env)
    if res.returncode != 0:
        _xfconf(["-c", channel, "-p", prop, "-r"], env)
        _xfconf(["-c", channel, "-p", prop, "-n", "-t", typ, "-s", value], env)


def _xfconf_set_int_array(
    channel: str, prop: str, values: list[int], env: dict[str, str]
) -> None:
    if not values:
        return
    args = ["-c", channel, "-p", prop, "-n", "-a"]
    for val in values:
        args.extend(["-t", "int", "-s", str(val)])
    res = _xfconf(args, env)
    if res.returncode != 0:
        _xfconf(["-c", channel, "-p", prop, "-r"], env)
        _xfconf(args, env)


def _discover_panel_plugins(env: dict[str, str]) -> dict[int, str]:
    res = _xfconf(["-c", "xfce4-panel", "-l", "-v"], env)
    plugins: dict[int, str] = {}
    if res.returncode != 0:
        return plugins
    for line in res.stdout.splitlines():
        match = re.match(r"^/plugins/plugin-(\d+)\s+(\S+)\s*$", line.strip())
        if match:
            plugins[int(match.group(1))] = match.group(2)
    return plugins


def _discover_panel1_ids(env: dict[str, str]) -> list[int]:
    res = _xfconf(["-c", "xfce4-panel", "-p", "/panels/panel-1/plugin-ids"], env)
    if res.returncode != 0:
        return []
    ids: list[int] = []
    for line in res.stdout.splitlines():
        tok = line.strip()
        if tok.isdigit():
            ids.append(int(tok))
    return ids


def _clean_panel1_plugin_ids(
    current_ids: list[int], plugin_types: dict[int, str]
) -> tuple[list[int], list[int]]:
    """Filter out pager/actions/audio/power plugins and deduplicate adjacent separators."""
    kept: list[int] = []
    tasklist_ids: list[int] = []
    for pid in current_ids:
        ptype = plugin_types.get(pid)
        if not ptype or ptype in _REMOVED_PANEL_PLUGINS:
            continue
        if ptype == "tasklist":
            tasklist_ids.append(pid)
        # Avoid back-to-back non-expanding separators when middle widgets were removed.
        if ptype == "separator" and kept and plugin_types.get(kept[-1]) == "separator":
            continue
        kept.append(pid)
    # Keep a small trailing transparent separator after the clock so time text
    # never touches the right viewport edge.
    trailing_sep = next(
        (
            pid
            for pid, ptype in sorted(plugin_types.items())
            if ptype == "separator" and pid not in kept and pid >= 11
        ),
        None,
    )
    if kept and plugin_types.get(kept[-1]) == "clock" and trailing_sep is not None:
        kept.append(trailing_sep)
    return kept, tasklist_ids


def _discover_backdrop_prefixes(env: dict[str, str]) -> list[str]:
    res = _xfconf(["-c", "xfce4-desktop", "-l"], env)
    prefixes: set[str] = {
        "/backdrop/screen0/monitorscreen/workspace0",
        "/backdrop/screen0/monitor0/workspace0",
        "/backdrop/screen0/monitordefault/workspace0",
    }
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            match = re.match(r"^(/backdrop/screen\d+/[^/\s]+/workspace\d+)/", line.strip())
            if match:
                prefixes.add(match.group(1))
    return sorted(prefixes)


def reset_desktop_icon_layout(home: Path) -> int:
    """Remove cached xfdesktop icon coordinates so icons repack cleanly from top-left."""
    desktop_cfg = home / ".config/xfce4/desktop"
    removed = 0
    if desktop_cfg.is_dir():
        for rc_file in desktop_cfg.glob("icons.screen*.rc"):
            try:
                rc_file.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def apply_desktop_appearance() -> None:
    """Apply clean Xfce compositor, panel, wallpaper, and icon settings live."""
    home, env = _session_env()
    wallpaper = write_minimal_wallpaper(home / WALLPAPER_REL)
    if not shutil.which("xfconf-query"):
        return

    # Use Ubuntu's bright Humanity folder/place icons when installed so Home is
    # crisp and legible against the dark slate wallpaper instead of dark gray Adwaita.
    if Path("/usr/share/icons/Humanity/index.theme").is_file():
        _xfconf_set("xsettings", "/Net/IconThemeName", "string", "Humanity", env)

    # 1. Disable software compositing & shadows on GPU-less Xvfb.
    _xfconf_set("xfwm4", "/general/use_compositing", "bool", "false", env)
    _xfconf_set("xfwm4", "/general/show_dock_shadow", "bool", "false", env)
    _xfconf_set("xfwm4", "/general/show_frame_shadow", "bool", "false", env)
    _xfconf_set("xfwm4", "/general/show_popup_shadow", "bool", "false", env)
    _xfconf_set("xfwm4", "/general/workspace_count", "int", "1", env)

    # 2. Clean single top panel (drop ghosting autohide panel-2, pager, user actions, handle).
    plugin_types = _discover_panel_plugins(env)
    current_ids = _discover_panel1_ids(env)
    kept_ids, tasklist_ids = _clean_panel1_plugin_ids(current_ids, plugin_types)
    _xfconf_set_int_array("xfce4-panel", "/panels", [1], env)
    _xfconf(["-c", "xfce4-panel", "-p", "/panels/panel-2", "-r", "-R"], env)
    _xfconf_set("xfce4-panel", "/panels/panel-1/size", "uint", "28", env)
    _xfconf_set("xfce4-panel", "/panels/panel-1/icon-size", "uint", "16", env)
    _xfconf_set("xfce4-panel", "/panels/panel-1/length", "uint", "100", env)
    _xfconf_set("xfce4-panel", "/panels/panel-1/position-locked", "bool", "true", env)
    for tid in tasklist_ids or [2]:
        _xfconf_set("xfce4-panel", f"/plugins/plugin-{tid}/show-handle", "bool", "false", env)
        _xfconf_set("xfce4-panel", f"/plugins/plugin-{tid}/flat-buttons", "bool", "true", env)
        _xfconf_set("xfce4-panel", f"/plugins/plugin-{tid}/grouping", "uint", "1", env)
    if kept_ids:
        # Ensure trailing separator is transparent and non-expanding.
        if plugin_types.get(kept_ids[-1]) == "separator":
            _xfconf_set("xfce4-panel", f"/plugins/plugin-{kept_ids[-1]}/style", "uint", "0", env)
            _xfconf_set("xfce4-panel", f"/plugins/plugin-{kept_ids[-1]}/expand", "bool", "false", env)
        _xfconf_set_int_array("xfce4-panel", "/panels/panel-1/plugin-ids", kept_ids, env)
    if shutil.which("xfce4-panel") and _process_running("xfce4-panel"):
        _run_desktop_action(["xfce4-panel", "-r"], env, timeout=10.0)
        # Wait briefly for the panel to finish restarting cleanly.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if _process_running("xfce4-panel"):
                time.sleep(0.3)
                break
            time.sleep(0.15)

    # 3. Set clean minimal wallpaper and desktop icon appearance.
    # Keep Home (matches Ubuntu desktop and gives quick access to Documents/Downloads),
    # while hiding File System (root /), Removable, and Trash.
    for prefix in _discover_backdrop_prefixes(env):
        _xfconf_set("xfce4-desktop", f"{prefix}/last-image", "string", str(wallpaper), env)
        _xfconf_set("xfce4-desktop", f"{prefix}/image-style", "int", "5", env)
        _xfconf_set("xfce4-desktop", f"{prefix}/color-style", "int", "0", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/file-icons/show-filesystem", "bool", "false", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/file-icons/show-home", "bool", "true", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/file-icons/show-removable", "bool", "false", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/file-icons/show-trash", "bool", "false", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/icon-size", "uint", "44", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/use-custom-font-size", "bool", "true", env)
    _xfconf_set("xfce4-desktop", "/desktop-icons/font-size", "double", "9.0", env)
    reset_desktop_icon_layout(home)
    if shutil.which("xfdesktop") and _process_running("xfdesktop"):
        # Only signal an already-running xfdesktop instance: invoking
        # `xfdesktop --reload` when no daemon is active spawns xfdesktop in the
        # foreground and hangs until killed.
        _run_desktop_action(["xfdesktop", "--reload"], env, timeout=8.0)
        _run_desktop_action(["xfdesktop", "--arrange"], env, timeout=8.0)
        time.sleep(0.3)
    print("desktop appearance configured", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] != ["--apply"]:
        raise ValueError("Expected --apply")
    apply_desktop_appearance()
