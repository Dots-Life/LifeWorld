"""Ordinary browser bookmarks and launchers for the guest's public applications.

This module can run as a self-contained provisioning script under the persona's
OS account. Only product names, domains and public URLs enter the guest profile.
"""

from __future__ import annotations

import ast
import base64
import json
import os
from pathlib import Path
import pwd
import shutil
import struct
import subprocess
import time
import uuid
from typing import Any

_BOOKMARK_FOLDER_NAME = "常用网站"

_FOLDER_GUID = "7b5bb9df-58ef-4fd0-a85b-60f3348a721a"
# Kept equal to harbor_cua.guest_paths.BROWSER_PROFILE; this file runs inside
# the guest from its source text and cannot import the package.
BROWSER_PROFILE_ROOT = "/var/lib/chromium/profile"


def decode_icon(path):
    """Exercise the desktop's image decoder, not the browser's SVG renderer."""
    # This self-contained function executes with the guest's distro Python;
    # the controller virtualenv deliberately does not provide PyGObject.
    import gi  # ty: ignore[unresolved-import]

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf  # ty: ignore[unresolved-import]

    try:
        pixels = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 64, 64, True)
    except Exception as error:
        raise RuntimeError(
            "Desktop cannot decode application icon: " + str(path)
        ) from error
    if pixels.get_width() <= 0 or pixels.get_height() <= 0:
        raise RuntimeError("Application icon is empty: " + str(path))
    if pixels.get_has_alpha():
        raw, stride, channels = (
            pixels.get_pixels(),
            pixels.get_rowstride(),
            pixels.get_n_channels(),
        )
        if not any(
            raw[y * stride + x * channels + channels - 1]
            for y in range(pixels.get_height())
            for x in range(pixels.get_width())
        ):
            raise RuntimeError("Application icon is transparent: " + str(path))


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_ICO_MAGIC = b"\x00\x00\x01\x00"


def normalize_icon_file(path: Path) -> Path:
    """Align downloaded icon file format/extension so GdkPixbuf decodes .ico/.png cleanly.

    World Engine serves each app's configured ``client.icon`` at ``.../icons/<app>.svg``
    regardless of whether the source asset is SVG, PNG, or a Windows ICO container.
    GdkPixbuf rejects PNG-in-ICO containers when misnamed ``.svg``; extracting the
    largest embedded PNG frame (or matching the true extension) lets GdkPixbuf decode
    valid assets while still failing closed on corrupt or empty files.
    """
    if not path.is_file():
        return path
    data = path.read_bytes()
    if data.startswith(_PNG_MAGIC):
        target = path.with_suffix(".png")
        if target != path:
            path.replace(target)
        return target
    if len(data) >= 6 and data[:4] == _ICO_MAGIC:
        count = struct.unpack_from("<H", data, 4)[0]
        best_png: tuple[int, int, bytes] | None = None
        for idx in range(min(count, 64)):
            entry_off = 6 + idx * 16
            if entry_off + 16 > len(data):
                break
            w, h, _col, _res, _planes, _bpp, size, offset = struct.unpack_from(
                "<BBBBHHII", data, entry_off
            )
            if size == 0 or offset + size > len(data):
                continue
            frame = data[offset : offset + size]
            if frame.startswith(_PNG_MAGIC):
                area = (w or 256) * (h or 256)
                cand = (area, size, frame)
                if best_png is None or cand[:2] > best_png[:2]:
                    best_png = cand
        if best_png is not None:
            target = path.with_suffix(".png")
            target.write_bytes(best_png[2])
            if target != path:
                path.unlink(missing_ok=True)
            return target
        target = path.with_suffix(".ico")
        if target != path:
            path.replace(target)
        return target
    return path


def prepare_launchers(home, apps, *, decoder=decode_icon):
    """Use decoded, absolute icon files so a missing theme cache cannot blank them."""
    for app in apps:
        icon = normalize_icon_file(
            home / ".local/share/icons/hicolor/scalable/apps" / (app["icon"] + ".svg")
        )
        decoder(icon)
        for folder in (home / "Desktop", home / ".local/share/applications"):
            entry = folder / app["launcher"]
            if not entry.is_file() or entry.stat().st_uid != os.getuid():
                raise RuntimeError(
                    "Application launcher has the wrong owner: " + app["name"]
                )
            rows = entry.read_text().splitlines()
            if sum(row.startswith("Icon=") for row in rows) != 1:
                raise RuntimeError(
                    "Application launcher needs exactly one icon: " + app["name"]
                )
            # Write in place to retain executable bits and desktop trust metadata.
            entry.write_text(
                "\n".join(
                    "Icon=" + str(icon) if row.startswith("Icon=") else row
                    for row in rows
                )
                + "\n"
            )


def configure(profile, apps, icon_directory):
    profile.mkdir(parents=True, exist_ok=True)
    for app in apps:
        if not any(
            (icon_directory / (app["icon"] + ext)).is_file()
            for ext in (".svg", ".png", ".ico")
        ):
            raise RuntimeError("Application icon is missing: " + app["name"])
    bookmarks = profile / "Bookmarks"
    now = str(int((time.time() + 11644473600) * 1_000_000))

    def folder(name, identifier):
        return {
            "children": [],
            "date_added": now,
            "date_modified": now,
            "guid": str(uuid.uuid4()),
            "id": str(identifier),
            "name": name,
            "type": "folder",
        }

    value: dict[str, Any]
    if bookmarks.exists():
        value = json.loads(bookmarks.read_text())
        if (
            not isinstance(value.get("roots"), dict)
            or "bookmark_bar" not in value["roots"]
        ):
            raise RuntimeError("Browser bookmarks are malformed")
    else:
        value = {
            "version": 1,
            "roots": {
                "bookmark_bar": folder("书签栏", 1),
                "other": folder("其他书签", 2),
                "synced": folder("移动设备书签", 3),
            },
        }
    ids = []

    def visit(node):
        if str(node.get("id", "")).isdigit():
            ids.append(int(node["id"]))
        for child in node.get("children", []):
            visit(child)

    for root in value["roots"].values():
        visit(root)
    next_id = max(ids, default=3) + 1
    bar = value["roots"]["bookmark_bar"]
    bar["children"] = [
        item for item in bar["children"] if item.get("guid") != _FOLDER_GUID
    ]
    group = folder(_BOOKMARK_FOLDER_NAME, next_id)
    group["guid"] = _FOLDER_GUID
    for index, app in enumerate(apps, next_id + 1):
        group["children"].append(
            {
                "date_added": now,
                "guid": str(uuid.uuid4()),
                "id": str(index),
                "name": app["name"],
                "type": "url",
                "url": app["url"],
            }
        )
    bar["children"].insert(0, group)
    # Chrome owns and recomputes its optional bookmark checksum.
    value.pop("checksum", None)
    bookmarks.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    (profile / "start-page.html").unlink(missing_ok=True)
    preferences = profile / "Preferences"
    prefs = json.loads(preferences.read_text()) if preferences.exists() else {}
    prefs.setdefault("bookmark_bar", {})["show_on_all_tabs"] = False
    prefs["homepage"] = "about:blank"
    prefs.setdefault("session", {}).update(
        restore_on_startup=4, startup_urls=["about:blank"]
    )
    prefs["homepage_is_newtabpage"] = False
    prefs.setdefault("browser", {})["show_home_button"] = False
    prefs.setdefault("profile", {})["exit_type"] = "Normal"
    prefs["profile"]["exited_cleanly"] = True
    preferences.write_text(json.dumps(prefs, ensure_ascii=False) + "\n")
    return bookmarks


def provision(apps, browser):
    account = pwd.getpwuid(os.getuid())
    home = Path(account.pw_dir)
    if account.pw_name == "root":
        raise RuntimeError(
            "Public applications must be installed for the persona, not root"
        )
    stopped = subprocess.run(
        ["pkill", "-TERM", "-u", str(os.getuid()), "-f", "(^|/)(chrome|chromium)( |$)"],
        capture_output=True,
    )
    if stopped.returncode not in {0, 1}:
        raise RuntimeError(
            "Cannot stop the image browser before configuring its profile"
        )
    deadline = time.monotonic() + 10
    while (
        subprocess.run(
            ["pgrep", "-u", str(os.getuid()), "-f", "(^|/)(chrome|chromium)( |$)"],
            capture_output=True,
        ).returncode
        == 0
    ):
        if time.monotonic() >= deadline:
            raise RuntimeError("Browser did not close before profile initialization")
        time.sleep(0.2)
    # The image-managed launcher pins every browser start to this protected
    # profile (browser_policy._USER_DATA_DIR); the vendor default under
    # ~/.config is never used (v3.6 I-20).
    profile = Path(BROWSER_PROFILE_ROOT) / "Default"
    prepare_launchers(home, apps)
    bookmarks = configure(
        profile, apps, home / ".local/share/icons/hicolor/scalable/apps"
    )
    for app in apps:
        entry = home / ".local/share/applications" / app["launcher"]
        if not entry.is_file() or entry.stat().st_uid != os.getuid():
            raise RuntimeError(
                "Application launcher has the wrong owner: " + app["name"]
            )
    if shutil.which("gsettings"):
        env = {
            **os.environ,
            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus",
        }
        current = subprocess.run(
            ["gsettings", "get", "org.gnome.shell", "favorite-apps"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        favorites = ast.literal_eval(current.stdout.removeprefix("@as ").strip())
        required = [app["launcher"] for app in apps]
        merged = required + [name for name in favorites if name not in required]
        subprocess.run(
            ["gsettings", "set", "org.gnome.shell", "favorite-apps", repr(merged)],
            env=env,
            check=True,
        )
    print(
        json.dumps(
            {"bookmarks": str(bookmarks), "applications": len(apps)}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    import sys

    payload = json.loads(base64.b64decode(sys.argv[1]))
    provision(payload["apps"], payload["browser"])
