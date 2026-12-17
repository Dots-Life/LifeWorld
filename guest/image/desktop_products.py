"""Install ordinary desktop launchers and file associations in an unbound image.

Executed with the image's Python/GdkPixbuf, after signed Ubuntu packages install.
No wrapper changes application behavior, privileges or file access.
"""

from configparser import ConfigParser
import argparse
import gettext
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess

PRODUCTS = (
    (
        "libreoffice-writer.desktop",
        "LibreOffice Writer",
        (
            "application/vnd.oasis.opendocument.text",
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
    ),
    (
        "libreoffice-calc.desktop",
        "LibreOffice Calc",
        (
            "application/vnd.oasis.opendocument.spreadsheet",
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "text/csv",
        ),
    ),
    (
        "libreoffice-impress.desktop",
        "LibreOffice Impress",
        (
            "application/vnd.oasis.opendocument.presentation",
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
    ),
    (
        "libreoffice-draw.desktop",
        "LibreOffice Draw",
        ("application/vnd.oasis.opendocument.graphics",),
    ),
    ("org.gnome.Evince.desktop", "文档查看器", ("application/pdf",)),
    ("org.xfce.mousepad.desktop", "文本编辑器", ("text/plain",)),
    (
        "org.xfce.ristretto.desktop",
        "图片查看器",
        ("image/png", "image/jpeg", "image/gif", "image/bmp", "image/tiff"),
    ),
    (
        "xarchiver.desktop",
        "归档管理器",
        (
            "application/zip",
            "application/x-7z-compressed",
            "application/x-tar",
            "application/gzip",
            "application/x-bzip",
        ),
    ),
    ("galculator.desktop", "计算器", ()),
)


def configuration(path):
    value = ConfigParser(interpolation=None, delimiters=("=",), strict=True)
    value.optionxform = str
    value.read(path, encoding="utf-8")
    return value


def resolve_icon(name):
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    paths = (
        [Path(name)]
        if name.startswith("/")
        else [
            Path("/usr/share/icons") / theme / size / "apps" / (name + suffix)
            for theme in ("hicolor", "Adwaita")
            for size in ("scalable", "256x256", "128x128", "64x64", "48x48", "32x32")
            for suffix in (".svg", ".png", ".xpm")
        ]
        + [
            Path("/usr/share/pixmaps") / (name + suffix)
            for suffix in (".svg", ".png", ".xpm")
        ]
    )
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        raise ValueError("Desktop icon is unavailable: " + name)
    pixels = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 64, 64, True)
    if pixels.get_width() < 1 or pixels.get_height() < 1:
        raise ValueError("Desktop icon is empty: " + name)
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
            raise ValueError("Desktop icon is transparent: " + name)
    return str(path)


def write(path, value, *, desktop=False):
    if path.is_symlink():
        raise ValueError("Image launcher path must not be a symlink: " + str(path))
    with path.open("w", encoding="utf-8") as output:
        value.write(output, space_around_delimiters=False)
    os.chmod(path, 0o755 if desktop else 0o644)
    os.chown(path, 1000 if desktop else 0, 1000 if desktop else 0)


def install():
    if os.getuid() != 0:
        raise PermissionError(
            "Desktop products install only while building an unbound image"
        )
    desktop = Path("/home/user/Desktop")
    overrides = Path("/usr/local/share/applications")
    for path in (desktop, overrides):
        if path.is_symlink():
            raise ValueError("Desktop installation directory must be real")
        path.mkdir(parents=True, exist_ok=True)
    os.chown(desktop, 1000, 1000)
    associations = configuration(Path("/etc/xdg/mimeapps.list"))
    if not associations.has_section("Default Applications"):
        associations.add_section("Default Applications")
    receipt = {"products": [], "associations": {}}
    for name, chinese_name, mimes in PRODUCTS:
        source = Path("/usr/share/applications") / name
        if not source.is_file():
            raise ValueError("Signed package did not install " + name)
        value = configuration(source)
        entry = value["Desktop Entry"]
        command = shlex.split(entry["Exec"])
        if (
            entry["Type"] != "Application"
            or not command
            or shutil.which(command[0]) is None
        ):
            raise ValueError("Desktop application is not executable: " + name)
        if (
            entry.get("Hidden", "false") == "true"
            or entry.get("NoDisplay", "false") == "true"
        ):
            raise ValueError("Expected desktop product is hidden: " + name)
        icon = resolve_icon(entry["Icon"])
        entry["Icon"] = icon
        entry["Name[zh_CN]"] = chinese_name
        # Keep the distro Exec/TryExec, MIME declarations and desktop actions.
        write(overrides / name, value)
        write(desktop / name, value, desktop=True)
        declared = set(entry.get("MimeType", "").split(";"))
        for mime in mimes:
            if mime not in declared:
                raise ValueError(name + " does not advertise " + mime)
            associations["Default Applications"][mime] = name + ";"
            receipt["associations"][mime] = name
        receipt["products"].append(
            {
                "launcher": name,
                "name": chinese_name,
                "exec": entry["Exec"],
                "icon": icon,
            }
        )
    write(Path("/etc/xdg/mimeapps.list"), associations)
    # Xfce's generic mail launcher otherwise offers an unconfigured application
    # selector. No mail product/account/backend is installed in this image.
    mail = configuration(Path("/usr/share/applications/xfce4-mail-reader.desktop"))
    if mail.has_section("Desktop Entry"):
        mail["Desktop Entry"]["Hidden"] = "true"
        write(overrides / "xfce4-mail-reader.desktop", mail)
    # Ordinary managed-desktop preferences. Users can re-enable these hints;
    # they must not appear asynchronously over a newly focused document.
    preferences = Path("/etc/libreoffice/registry/desktop-defaults.xcd")
    preferences.write_text(
        '<?xml version="1.0"?>\n'
        '<oor:data xmlns:oor="http://openoffice.org/2001/registry">'
        '<dependency file="main"/>'
        '<oor:component-data oor:name="Common" oor:package="org.openoffice.Office">'
        '<node oor:name="Misc"><prop oor:name="ShowTipOfTheDay"><value>false</value></prop></node>'
        "</oor:component-data>"
        '<oor:component-data oor:name="Infobar" oor:package="org.openoffice.Office.UI">'
        '<node oor:name="Enabled"><prop oor:name="WhatsNew"><value>false</value></prop></node>'
        "</oor:component-data></oor:data>\n"
    )
    preferences.chmod(0o644)
    path = Path("/usr/local/share/desktop-helpers/desktop-products.json")
    path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    path.chmod(0o600)
    return receipt


def verify():
    """Check user-visible files, image decoding, locale catalogs and MIME lookup."""
    if os.getuid() != 1000:
        raise PermissionError(
            "Desktop acceptance must use the ordinary desktop account"
        )
    result = {"products": [], "associations": {}, "translations": {}}
    for name, chinese_name, mimes in PRODUCTS:
        path = Path("/home/user/Desktop") / name
        if (
            path.is_symlink()
            or path.stat().st_uid != 1000
            or not os.access(path, os.X_OK)
        ):
            raise ValueError("Desktop launcher has unsafe ownership or mode: " + name)
        entry = configuration(path)["Desktop Entry"]
        if (
            entry["Name[zh_CN]"] != chinese_name
            or not Path(entry["Icon"]).is_absolute()
        ):
            raise ValueError("Desktop label or icon path differs from installation")
        resolve_icon(entry["Icon"])
        for mime in mimes:
            found = subprocess.check_output(
                ["/usr/bin/xdg-mime", "query", "default", mime], text=True, timeout=5
            ).strip()
            if found != name:
                raise ValueError(
                    "File association does not resolve to " + name + ": " + mime
                )
            result["associations"][mime] = found
        result["products"].append(
            {
                "launcher": name,
                "name": chinese_name,
                "icon": entry["Icon"],
                "exec": entry["Exec"],
            }
        )
    for domain, directory in [
        ("mousepad", "/usr/share/locale"),
        ("ristretto", "/usr/share/locale"),
        ("xarchiver", "/usr/share/locale"),
        ("galculator", "/usr/share/locale"),
        ("evince", "/usr/share/locale-langpack"),
    ]:
        translated = gettext.translation(domain, directory, languages=["zh_CN"])
        count = sum(
            isinstance(v, str) and any("\u4e00" <= c <= "\u9fff" for c in v)
            for v in translated._catalog.values()
        )
        if count < 10:
            raise ValueError(
                "Chinese application translation is unavailable: " + domain
            )
        result["translations"][domain] = count
    office = Path("/usr/lib/libreoffice/program/resource/zh_CN/LC_MESSAGES")
    if not office.is_dir() or not list(office.glob("*.mo")):
        raise ValueError("LibreOffice Chinese resources are unavailable")
    result["translations"]["libreoffice"] = len(list(office.glob("*.mo")))
    result["chinese_font"] = subprocess.check_output(
        ["/usr/bin/fc-match", "-f", "%{family}", "sans-serif:lang=zh-cn"],
        text=True,
        timeout=10,
    )
    if "Noto Sans CJK" not in result["chinese_font"]:
        raise ValueError("The pinned Chinese desktop font did not resolve")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    print(json.dumps(verify() if args.verify else install(), ensure_ascii=False))
