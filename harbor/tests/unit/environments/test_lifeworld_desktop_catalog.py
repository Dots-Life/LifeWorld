import json
import struct

import pytest

from harbor.environments.lifeworld.desktop_catalog import (
    configure,
    normalize_icon_file,
    prepare_launchers,
    _FOLDER_GUID,
)


APPS = [
    {
        "name": name,
        "domain": domain,
        "url": f"http://{domain}/gui/{identifier}/",
        "icon": identifier,
        "launcher": identifier + ".desktop",
    }
    for identifier, name, domain in [
        ("neighborhub", "邻里活动台", "neighborhub.app"),
        ("paperdesk", "纸间文印", "paperdesk.app"),
        ("bank", "鼎信银行", "dingxinbank.cn"),
        ("shorebridge_translation", "岸桥译件柜台", "shorebridge.app"),
    ]
]


def icons(root, apps):
    root.mkdir()
    for app in apps:
        (root / (app["icon"] + ".svg")).write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><rect width="40" height="40" fill="#167766"/></svg>'
        )


def test_browser_starts_blank_with_existing_app_bookmarks(tmp_path):
    root = tmp_path / "icons"
    icons(root, APPS)
    profile = tmp_path / "profile"
    page = configure(profile, APPS, root)
    body = page.read_text()
    assert "LifeWorld" not in body
    for app in APPS:
        assert app["name"] in body and app["url"] in body
    assert not (profile / "start-page.html").exists()
    data = json.loads((profile / "Bookmarks").read_text())
    group = next(
        x
        for x in data["roots"]["bookmark_bar"]["children"]
        if x["guid"] == _FOLDER_GUID
    )
    assert [x["url"] for x in group["children"]] == [app["url"] for app in APPS]
    prefs = json.loads((profile / "Preferences").read_text())
    assert (
        prefs["homepage"] == "about:blank"
        and not prefs["bookmark_bar"]["show_on_all_tabs"]
    )


def test_refresh_replaces_owned_bookmarks_and_keeps_personal_folders(tmp_path):
    root = tmp_path / "icons"
    icons(root, APPS)
    profile = tmp_path / "profile"
    configure(profile, APPS, root)
    bookmarks = profile / "Bookmarks"
    data = json.loads(bookmarks.read_text())
    own = {
        "id": "50",
        "guid": "personal",
        "name": "自己的书签",
        "type": "url",
        "url": "https://personal.cn",
    }
    data["roots"]["bookmark_bar"]["children"].append(own)
    bookmarks.write_text(json.dumps(data))
    configure(profile, [APPS[2]], root)
    data = json.loads(bookmarks.read_text())
    bar = data["roots"]["bookmark_bar"]["children"]
    assert own in bar
    group = next(x for x in bar if x["guid"] == _FOLDER_GUID)
    assert len(group["children"]) == 1 and group["children"][0]["name"] == "鼎信银行"


def test_missing_icon_and_corrupt_profile_fail_explicitly(tmp_path):
    with pytest.raises(RuntimeError, match="icon is missing"):
        configure(tmp_path / "profile", APPS, tmp_path)
    root = tmp_path / "icons"
    icons(root, APPS)
    (tmp_path / "profile/Bookmarks").write_text('{"roots":{}}')
    with pytest.raises(RuntimeError, match="malformed"):
        configure(tmp_path / "profile", APPS, root)


def test_launcher_icons_use_verified_absolute_files_and_keep_execute_bits(tmp_path):
    decoded = []
    for app in APPS:
        for folder in (tmp_path / "Desktop", tmp_path / ".local/share/applications"):
            folder.mkdir(parents=True, exist_ok=True)
            entry = folder / app["launcher"]
            entry.write_text(
                "[Desktop Entry]\nType=Application\nIcon=" + app["icon"] + "\n"
            )
            entry.chmod(0o700)
    prepare_launchers(tmp_path, APPS, decoder=decoded.append)
    assert len(decoded) == len(APPS)
    for app, icon in zip(APPS, decoded, strict=True):
        assert icon.is_absolute()
        for folder in (tmp_path / "Desktop", tmp_path / ".local/share/applications"):
            entry = folder / app["launcher"]
            assert "Icon=" + str(icon) + "\n" in entry.read_text()
            assert entry.stat().st_mode & 0o777 == 0o700


def test_undecodable_icon_prevents_successful_desktop_provisioning(tmp_path):
    def reject(path):
        raise RuntimeError("Desktop cannot decode application icon")

    with pytest.raises(RuntimeError, match="cannot decode"):
        prepare_launchers(tmp_path, APPS, decoder=reject)


def test_catalog_profile_is_the_launcher_pinned_profile():
    """The catalog must write where the managed launcher points Chrome (I-20)."""
    import importlib.util
    from pathlib import Path

    from harbor.environments.lifeworld import desktop_catalog
    from harbor_cua.guest_paths import BROWSER_PROFILE

    script = (
        Path(__file__).resolve().parents[3]
        / "adapters/lifeworld/desktop_apps/browser_policy.py"
    )
    spec = importlib.util.spec_from_file_location("browser_policy_pin", script)
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    assert desktop_catalog.BROWSER_PROFILE_ROOT == BROWSER_PROFILE == policy._USER_DATA_DIR
    source = Path(desktop_catalog.__file__).read_text()
    assert '".config"' not in source and "google-chrome\" / \"Default\"" not in source


def test_normalize_icon_file_extracts_largest_png_from_ico_and_updates_launcher(tmp_path):
    png16 = b"\x89PNG\r\n\x1a\n" + b"small"
    png48 = b"\x89PNG\r\n\x1a\n" + b"larger-48x48-frame"
    off1 = 6 + 2 * 16
    off2 = off1 + len(png16)
    ico = (
        struct.pack("<HHH", 0, 1, 2)
        + struct.pack("<BBBBHHII", 16, 16, 0, 0, 1, 32, len(png16), off1)
        + struct.pack("<BBBBHHII", 48, 48, 0, 0, 1, 32, len(png48), off2)
        + png16
        + png48
    )
    icons_dir = tmp_path / ".local/share/icons/hicolor/scalable/apps"
    icons_dir.mkdir(parents=True)
    misnamed = icons_dir / "skytrack.svg"
    misnamed.write_bytes(ico)

    app = {
        "name": "SkyTrack",
        "domain": "skytrack.app",
        "url": "https://skytrack.app/",
        "icon": "skytrack",
        "launcher": "skytrack.desktop",
    }
    for folder in (tmp_path / "Desktop", tmp_path / ".local/share/applications"):
        folder.mkdir(parents=True, exist_ok=True)
        entry = folder / app["launcher"]
        entry.write_text("[Desktop Entry]\nType=Application\nIcon=skytrack\n")
        entry.chmod(0o700)

    decoded = []
    prepare_launchers(tmp_path, [app], decoder=decoded.append)
    assert len(decoded) == 1
    out_icon = decoded[0]
    assert out_icon == icons_dir / "skytrack.png"
    assert out_icon.read_bytes() == png48
    assert not misnamed.exists()
    assert f"Icon={out_icon}\n" in (tmp_path / "Desktop/skytrack.desktop").read_text()
    # configure() accepts the normalized .png icon without requiring the old .svg path.
    configure(tmp_path / "profile", [app], icons_dir)

    # Raw PNG misnamed as .svg is renamed to .png cleanly.
    raw_png_svg = icons_dir / "mailhub.svg"
    raw_png_svg.write_bytes(png48)
    assert normalize_icon_file(raw_png_svg) == icons_dir / "mailhub.png"
    assert not raw_png_svg.exists()
