"""Seal an explicitly prepared Ubuntu desktop tree as a native guest image.

Preparation uses signed distro/vendor packages. This builder never copies the
developer's operating system, credentials, World implementation or host budgets.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
from guest_paths import AGENTS_RECEIPT, SHARE_ROOT, relative as guest_relative


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            digest.update(data)
    return digest.hexdigest()


def execute(root, *argv):
    return subprocess.check_output(
        ["chroot", str(root), *argv],
        text=True,
        env={
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
            "DEBIAN_FRONTEND": "noninteractive",
        },
    ).strip()


def install(source, target, mode):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        target.unlink()
    shutil.copyfile(source, target)
    target.chmod(mode)


def install_desktop_panel(source, target):
    """Install a clean single-bar panel for a GPU-less Xvfb desktop."""
    tree = ET.parse(source)
    panels = tree.find("./property[@name='panels']")
    plugins = tree.find("./property[@name='plugins']")
    audio = tree.findall("./property[@name='plugins']/property[@value='pulseaudio']")
    if panels is None or plugins is None or len(audio) != 1:
        raise ValueError("unexpected pinned desktop panel audio configuration")

    # Remove panel-2 (auto-hiding bottom dock that smears under Xvfb) and its reference.
    for item in list(panels):
        if (item.tag == "value" and item.get("value") == "2") or item.get("name") == "panel-2":
            panels.remove(item)

    removed_types = {"pulseaudio", "pager", "actions", "power-manager-plugin"}
    removed_ids = {
        prop.get("name", "").removeprefix("plugin-")
        for prop in list(plugins)
        if prop.get("value") in removed_types
    }
    for prop in list(plugins):
        pid = prop.get("name", "").removeprefix("plugin-")
        if pid in removed_ids:
            plugins.remove(prop)
        elif prop.get("value") == "tasklist":
            for pname, ptype, pval in (
                ("show-handle", "bool", "false"),
                ("flat-buttons", "bool", "true"),
                ("grouping", "uint", "1"),
            ):
                if prop.find(f"./property[@name='{pname}']") is None:
                    ET.SubElement(prop, "property", name=pname, type=ptype, value=pval)

    panel1 = panels.find("./property[@name='panel-1']")
    if panel1 is not None:
        size = panel1.find("./property[@name='size']")
        if size is not None:
            size.set("value", "28")
        group = panel1.find("./property[@name='plugin-ids']")
        if group is not None:
            for item in list(group):
                if item.get("type") == "int" and item.get("value") in removed_ids:
                    group.remove(item)

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        target.unlink()
    tree.write(target, encoding="utf-8", xml_declaration=True)
    target.chmod(0o644)


def install_desktop_defaults(xfconf_dir, home=None):
    """Write clean xfwm4 (no Xvfb software compositing), xsettings, and xfdesktop defaults."""
    del home
    xfconf_dir.mkdir(parents=True, exist_ok=True)
    xfwm4 = xfconf_dir / "xfwm4.xml"
    xfwm4.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<channel name="xfwm4" version="1.0">\n'
        '  <property name="general" type="empty">\n'
        '    <property name="use_compositing" type="bool" value="false"/>\n'
        '    <property name="show_dock_shadow" type="bool" value="false"/>\n'
        '    <property name="show_frame_shadow" type="bool" value="false"/>\n'
        '    <property name="show_popup_shadow" type="bool" value="false"/>\n'
        '    <property name="workspace_count" type="int" value="1"/>\n'
        '  </property>\n'
        '</channel>\n',
        encoding="utf-8",
    )
    xfwm4.chmod(0o644)
    xfdesktop = xfconf_dir / "xfce4-desktop.xml"
    xfdesktop.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<channel name="xfce4-desktop" version="1.0">\n'
        '  <property name="desktop-icons" type="empty">\n'
        '    <property name="icon-size" type="uint" value="44"/>\n'
        '    <property name="use-custom-font-size" type="bool" value="true"/>\n'
        '    <property name="font-size" type="double" value="9.0"/>\n'
        '    <property name="file-icons" type="empty">\n'
        '      <property name="show-filesystem" type="bool" value="false"/>\n'
        '      <property name="show-home" type="bool" value="true"/>\n'
        '      <property name="show-removable" type="bool" value="false"/>\n'
        '      <property name="show-trash" type="bool" value="false"/>\n'
        '    </property>\n'
        '  </property>\n'
        '</channel>\n',
        encoding="utf-8",
    )
    xfdesktop.chmod(0o644)
    xsettings = xfconf_dir / "xsettings.xml"
    xsettings.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<channel name="xsettings" version="1.0">\n'
        '  <property name="Net" type="empty">\n'
        '    <property name="IconThemeName" type="string" value="Humanity"/>\n'
        '  </property>\n'
        '</channel>\n',
        encoding="utf-8",
    )
    xsettings.chmod(0o644)


def verify_pdf_tools(root):
    """Exercise ordinary user extraction, page rendering and OCR before sealing."""
    fixture = Path(__file__).with_name("pdf-check.pdf")
    stage = root / "tmp/pdf-tools-check"
    stage.mkdir(mode=0o755)
    os.chown(stage, 1000, 1000)
    try:
        install(fixture, stage / "check.pdf", 0o644)
        prefix = ("/usr/sbin/runuser", "-u", "user", "--")
        execute(root, *prefix, "/usr/bin/pdfinfo", "/tmp/pdf-tools-check/check.pdf")
        text = execute(
            root,
            *prefix,
            "/usr/bin/pdftotext",
            "-layout",
            "/tmp/pdf-tools-check/check.pdf",
            "-",
        )
        if text.strip() != "ZEBRA73912":
            raise ValueError("desktop PDF extraction check failed")
        execute(
            root,
            *prefix,
            "/usr/bin/pdftoppm",
            "-f",
            "1",
            "-singlefile",
            "-r",
            "150",
            "-png",
            "/tmp/pdf-tools-check/check.pdf",
            "/tmp/pdf-tools-check/scan",
        )
        ocr = execute(
            root,
            *prefix,
            "/usr/bin/tesseract",
            "/tmp/pdf-tools-check/scan.png",
            "stdout",
            "-l",
            "chi_sim+eng",
        )
        if ocr.strip() != "ZEBRA73912":
            raise ValueError("desktop rendered-page OCR check failed")
    finally:
        shutil.rmtree(stage)
    return sha256(fixture)


def assemble(args):
    root = args.prepared_root.resolve(strict=True)
    harbor = args.harbor_root.resolve(strict=True)
    server = args.guest_server.resolve(strict=True)
    output = args.output.resolve()
    if root == Path("/") or not (root / "etc/os-release").is_file():
        raise ValueError("an explicitly prepared guest root tree is required")
    if 'VERSION_ID="22.04"' not in (root / "etc/os-release").read_text():
        raise ValueError("desktop runtime requires Ubuntu 22.04")
    source_path = Path(__file__).with_name("sources.json")
    sources = json.loads(source_path.read_text())
    versions = execute(root, "dpkg-query", "-W", "-f=${Package}\t${Version}\n")
    installed = dict(row.split("\t") for row in versions.splitlines())
    software_receipt = root / "usr/local/share/native-software/installed.json"
    software = None
    expected_packages = dict(sources["packages"])
    if software_receipt.exists():
        info = software_receipt.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o077
            or software_receipt.parent.stat().st_mode & 0o077
        ):
            raise ValueError(
                "native software receipt must be protected by the image builder"
            )
        software = json.loads(software_receipt.read_text())
        if (
            software["schema_id"] != "lifeworld.native-software-installation"
            or software["base_packages_sha256"]
            != hashlib.sha256(
                json.dumps(sources["packages"], sort_keys=True).encode()
            ).hexdigest()
        ):
            raise ValueError(
                "native software was not built on the pinned base package set"
            )
        if expected_packages.keys() & software["added_distro_packages"].keys():
            raise ValueError("native software may not override base package versions")
        expected_packages.update(software["added_distro_packages"])
    if installed != expected_packages:
        missing = sorted(set(expected_packages) - set(installed))
        extra = sorted(set(installed) - set(expected_packages))
        changed = sorted(
            name
            for name in installed.keys() & expected_packages.keys()
            if installed[name] != expected_packages[name]
        )
        raise ValueError(
            f"desktop packages differ from the source lock: "
            f"missing={missing}, extra={extra}, changed={changed}"
        )
    browser_pkg = sources["browser"]["package"]
    sandbox_candidates = (
        [root / "opt/google/chrome/chrome-sandbox"]
        if browser_pkg == "google-chrome-stable"
        else [
            root / "usr/lib/chromium/chrome-sandbox",
            root / "usr/lib/chromium-browser/chrome-sandbox",
        ]
    )
    chrome_sandbox = next((p for p in sandbox_candidates if p.exists()), None)
    if chrome_sandbox is None:
        raise ValueError(
            f"the pinned browser sandbox helper for {browser_pkg} is missing"
        )
    sandbox_info = chrome_sandbox.lstat()
    if (
        not stat.S_ISREG(sandbox_info.st_mode)
        or sandbox_info.st_uid != 0
        or stat.S_IMODE(sandbox_info.st_mode) != 0o4755
    ):
        raise ValueError(
            "the pinned browser sandbox helper must retain root-owned mode 4755"
        )
    if browser_pkg != "google-chrome-stable" and (root / "opt/google/chrome").exists():
        raise ValueError(
            "redistributable Chromium image must not contain proprietary /opt/google/chrome"
        )
    (root / guest_relative(SHARE_ROOT)).chmod(0o700)
    harnesses = json.loads((root / guest_relative(AGENTS_RECEIPT)).read_text())
    harness_lock = hashlib.sha256(
        json.dumps(sources["harnesses"], sort_keys=True).encode()
    ).hexdigest()
    if harnesses["source_lock_sha256"] != harness_lock:
        raise ValueError("installed harness receipt differs from the source lock")
    output.mkdir(parents=True, exist_ok=True)
    if (
        execute(
            root,
            "/usr/bin/python3",
            "-c",
            "import sys;print('.'.join(map(str,sys.version_info[:2])))",
        )
        != "3.10"
    ):
        raise ValueError("desktop runtime requires its declared Python 3.10 ABI")
    passwd = (root / "etc/passwd").read_text().splitlines()
    user = [row.split(":") for row in passwd if row.startswith("user:")]
    if user:
        if user[0][2:4] != ["1000", "1000"] or user[0][5:] != [
            "/home/user",
            "/bin/bash",
        ]:
            raise ValueError(
                "guest user identity differs from the current image contract"
            )
    else:
        execute(root, "groupadd", "--gid", "1000", "user")
        execute(
            root,
            "useradd",
            "--uid",
            "1000",
            "--gid",
            "1000",
            "--create-home",
            "--shell",
            "/bin/bash",
            "user",
        )
    execute(root, "passwd", "--lock", "root")
    execute(root, "passwd", "--lock", "user")
    if (root / "usr/bin/sudo").exists():
        raise ValueError("the evaluated guest must not contain a sudo launch path")
    home = root / "home/user"
    media = root / "media/user"
    media.mkdir(parents=True, exist_ok=True)
    os.chown(media, 1000, 1000)
    for name in (
        "Desktop",
        "Documents",
        "Downloads",
        "Pictures",
        "Music",
        "Videos",
        ".config",
        ".cache",
    ):
        directory = home / name
        directory.mkdir(exist_ok=True)
        os.chown(directory, 1000, 1000)
    xfconf_dir = home / ".config/xfce4/xfconf/xfce-perchannel-xml"
    panel = xfconf_dir / "xfce4-panel.xml"
    install_desktop_panel(root / "etc/xdg/xfce4/panel/default.xml", panel)
    install_desktop_defaults(xfconf_dir)
    for item in [
        panel,
        xfconf_dir / "xfwm4.xml",
        xfconf_dir / "xfce4-desktop.xml",
        xfconf_dir / "xsettings.xml",
        *panel.parents,
    ]:
        if item == home.parent:
            break
        os.chown(item, 1000, 1000)
    (root / "etc/locale.gen").write_text("en_US.UTF-8 UTF-8\nzh_CN.UTF-8 UTF-8\n")
    execute(root, "locale-gen")
    (root / "etc/default/locale").write_text("LANG=zh_CN.UTF-8\n")
    localtime = root / "etc/localtime"
    localtime.unlink(missing_ok=True)
    localtime.symlink_to("/usr/share/zoneinfo/Asia/Shanghai")
    (root / "etc/timezone").write_text("Asia/Shanghai\n")
    # v3.6 F-11: installer defaults; the per-Trial owner name replaces
    # "ubuntu" at product setup (guest_setup.configure).
    (root / "etc/hostname").write_text("ubuntu\n")
    (root / "etc/hosts").write_text(
        "127.0.0.1\tlocalhost\n127.0.1.1\tubuntu\n\n# The following lines are desirable for IPv6 capable hosts\n::1     ip6-localhost ip6-loopback\nfe00::0 ip6-localnet\nff00::0 ip6-mcastprefix\nff02::1 ip6-allnodes\nff02::2 ip6-allrouters\n"
    )
    (root / "etc/machine-id").write_text("")

    helpers = harbor / "adapters/lifeworld/desktop_apps"
    # A browser can display SVG even when Xfce/GdkPixbuf cannot. Fail image
    # admission before shipping a desktop whose application icons are blank.
    execute(
        root,
        "/usr/bin/python3",
        "-c",
        "\n".join(
            [
                "import gi",
                "gi.require_version('GdkPixbuf', '2.0')",
                "from gi.repository import GdkPixbuf",
                "loader = GdkPixbuf.PixbufLoader.new_with_type('svg')",
                'loader.write(b\'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><rect width="16" height="16" fill="#28785f"/></svg>\')',
                "loader.close()",
                "assert loader.get_pixbuf().get_width() == 16",
            ]
        ),
    )
    from xvfb_event_copy_patch import install as install_xvfb_correction

    xvfb_correction = install_xvfb_correction(root, sources["desktop_corrections"]["xvfb"])
    identities = {
        "pdf-check.pdf": verify_pdf_tools(root),
        **{name: sha256(Path(__file__).with_name(name)) for name in (
            "xvfb_event_copy_patch.py", "xvfb-event-copy-patch.json"
        )},
    }
    products_source = Path(__file__).with_name("desktop_products.py")
    products_stage = root / "tmp/desktop-products.py"
    install(products_source, products_stage, 0o644)
    try:
        execute(root, "/usr/bin/python3", "/tmp/desktop-products.py")
        execute(root, "/usr/bin/update-desktop-database", "/usr/local/share/applications")
        products_check = json.loads(execute(
            root, "/usr/sbin/runuser", "-u", "user", "--", "/usr/bin/env",
            "LANG=zh_CN.UTF-8", "XDG_CURRENT_DESKTOP=XFCE",
            "/usr/bin/python3", "/tmp/desktop-products.py", "--verify",
        ))
        (output / "desktop-products-check.json").write_text(
            json.dumps(products_check, ensure_ascii=False, indent=2) + "\n"
        )
    finally:
        products_stage.unlink(missing_ok=True)
    identities["desktop_products.py"] = sha256(products_source)
    for relative in (
        "usr/local/lib/product-clients",
        "usr/local/lib/xdg-desktop-bridge",
        "usr/local/libexec/xdg-desktop-bridge",
        "usr/local/libexec/app-connector",
    ):
        # Rebuilding a prepared tree must not retain superseded code, bytecode
        # docstrings or test files outside the current production inventory.
        destination = root / relative
        if destination.is_symlink():
            raise ValueError("client installation directory must not be a symlink")
        if destination.exists():
            shutil.rmtree(destination)
    for name in ("client_runtime.py", "product_client.py", "install_client.py"):
        source = helpers / name
        install(source, root / "usr/local/lib/product-clients" / name, 0o644)
        identities[name] = sha256(source)
    for adapter in ("python-tk", "gtk-webkit"):
        execute(
            root,
            "/usr/bin/python3",
            "/usr/local/lib/product-clients/client_runtime.py",
            "--probe",
            adapter,
        )
    # The managed launchers exec this setuid entrypoint: a terminal start enters
    # the desktop session so Chrome can read its private profile (I-18).
    browser_launch = root / "usr/local/libexec/browser-launch"
    browser_launch.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    subprocess.run(
        [
            "cc",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(helpers / "browser_launch.c"),
            "-o",
            str(browser_launch),
        ],
        check=True,
    )
    browser_launch.chmod(0o4755)
    identities["browser_launch.c"] = sha256(helpers / "browser_launch.c")
    # F-2b: Fix Chromium 156 GTK3 GtkFileChooserDialog registering Open with
    # response_id=0 (leaving Cancel as default) and default location-mode to
    # filename-entry so typing a path + Return submits cleanly.
    gtk_module_src = Path(__file__).with_name("gtk3_dialog_defaults.c")
    gtk_module_dst = root / "usr/lib/x86_64-linux-gnu/gtk-3.0/modules/libdialog-defaults.so"
    gtk_module_dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    subprocess.run(
        [
            "cc",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-shared",
            "-fPIC",
            str(gtk_module_src),
            "-ldl",
            "-o",
            str(gtk_module_dst),
        ],
        check=True,
    )
    gtk_module_dst.chmod(0o755)
    identities["gtk3_dialog_defaults.c"] = sha256(gtk_module_src)
    gtk_settings = root / "etc/gtk-3.0/settings.ini"
    gtk_settings.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    existing_gtk = gtk_settings.read_text(encoding="utf-8") if gtk_settings.is_file() else "[Settings]\n"
    if "gtk-modules" not in existing_gtk:
        gtk_settings.write_text(
            existing_gtk.rstrip("\n") + "\ngtk-modules = dialog-defaults\n",
            encoding="utf-8",
        )
        gtk_settings.chmod(0o644)
    schemas_dir = root / "usr/share/glib-2.0/schemas"
    if schemas_dir.is_dir():
        override = schemas_dir / "99_filechooser_defaults.gschema.override"
        override.write_text(
            "[org.gtk.Settings.FileChooser]\nlocation-mode='filename-entry'\n",
            encoding="utf-8",
        )
        override.chmod(0o644)
        subprocess.run(["glib-compile-schemas", str(schemas_dir)], check=True)
    # Run the existing image-managed browser policy inside the guest root so
    # absolute vendor symlinks cannot resolve into the developer's filesystem.
    policy = root / "tmp/browser-policy.py"
    install(helpers / "browser_policy.py", policy, 0o700)
    execute(root, "/usr/bin/python3", "/tmp/browser-policy.py")
    policy.unlink()
    # The launcher must pin the protected profile the controller seeds (I-20);
    # an older managed launcher used to be kept unchanged.
    from update_browser_image import verify_launcher

    installed_browsers = [
        name
        for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
        if (root / "usr/bin" / name).is_file()
    ]
    if not installed_browsers:
        raise FileNotFoundError("no managed desktop browser launcher found under /usr/bin")
    for name in installed_browsers:
        text = (root / "usr/bin" / name).read_text(encoding="utf-8")
        vendor = next(
            line for line in text.splitlines() if line.startswith("exec ")
        ).split()[2]
        verify_launcher(text, vendor)
    identities["browser_policy.py"] = sha256(helpers / "browser_policy.py")
    computer = root / "usr/local/lib/xdg-desktop-bridge"
    for name in (
        "computer.py",
        "computer_cli.py",
        "clipboard.py",
        "keyboard.py",
        "pointer.py",
        "screen.py",
    ):
        source = server.with_name(name)
        # The CLI entry point is installed under a neutral name (v3.8 F-2b).
        target = "bridge.py" if name == "computer_cli.py" else name
        install(source, computer / target, 0o644)
        identities[name] = sha256(source)
    for project, executable, launcher in (
        ("cua_mcp_server", "xdg-desktop-bridge", "desktop_control_mcp.c"),
        ("app_mcp_server", "app-connector", "application_mcp.c"),
    ):
        source = harbor / "adapters/lifeworld" / project
        destination = root / "usr/local/libexec" / executable
        for name in ("package.json", "package-lock.json"):
            install(source / name, destination / name, 0o644)
            identities[project + "/" + name] = sha256(source / name)
        for relative in sources["desktop_mcp_sources"][project]:
            path = source / relative
            if (
                path.is_symlink()
                or Path(relative).parts[0] != "src"
                or ".." in Path(relative).parts
            ):
                raise ValueError("invalid desktop runtime source: " + relative)
            install(path, destination / relative, 0o644)
            identities[project + "/" + relative] = sha256(path)
        subprocess.run(
            [
                "npm",
                "--prefix",
                str(destination),
                "ci",
                "--omit=dev",
                "--ignore-scripts",
            ],
            check=True,
        )
        subprocess.run(
            [
                "cc",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                str(source / launcher),
                "-o",
                str(root / "usr/local/bin" / executable),
            ],
            check=True,
        )
        (root / "usr/local/bin" / executable).chmod(
            0o4755 if executable == "app-connector" else 0o755
        )
        identities[project + "/launcher"] = sha256(source / launcher)
    shell_source = Path(__file__).with_name("shell_sandbox.c")
    shell_binary = root / "usr/local/lib/desktop-helpers/shell-sandbox"
    shell_binary.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    subprocess.run(
        [
            "cc",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(shell_source),
            "-o",
            str(shell_binary),
        ],
        check=True,
    )
    shell_binary.chmod(0o4755)
    real_shells = root / "usr/local/lib/desktop-helpers/shells"
    real_shells.mkdir(mode=0o700, exist_ok=True)
    real_shells.chmod(0o700)
    for name in ("bash", "dash"):
        source = root / "usr/bin" / name
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or source.is_symlink():
            raise ValueError(f"unexpected {name} shell image")
        os.replace(source, real_shells / name)
        (real_shells / name).chmod(0o755)
        install(shell_binary, source, 0o4755)
    identities["shell_sandbox.c"] = sha256(shell_source)
    # Exercise the actual MCP resize implementation; listing tools alone does
    # not detect a missing image executable or broken PNG delegate.
    execute(
        root,
        "/usr/local/bin/node",
        "--input-type=module",
        "-e",
        "import {execFileSync} from 'node:child_process';"
        "import {ScreenshotViewport} from '/usr/local/libexec/xdg-desktop-bridge/src/screenshot-viewport.js';"
        "const png=execFileSync('/usr/bin/convert',['-size','1280x800','xc:white','png:-']);"
        "const view=new ScreenshotViewport({getScreenSize:async()=>({width:1280,height:800}),"
        "screenshot:async()=>({base64:png.toString('base64')})});"
        "const shot=await view.screenshot();const data=Buffer.from(shot.base64,'base64');"
        "if(data.readUInt32BE(16)!==1280||data.readUInt32BE(20)!==720)"
        "throw new Error('MCP screenshot resize contract failed');",
    )
    runtime_parent = root / "usr/local/lib/desktop-helpers"
    runtime_parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    runtime_parent.chmod(0o755)
    # The user-side connectors live in clients/ beside the protected boot
    # implementation. Making their common parent private prevents every
    # installed harness from reaching its connector after dropping privileges.
    runtime = runtime_parent / "private"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime.chmod(0o700)
    install(server, runtime / "guest_process.py", 0o700)
    session = server.with_name("guest_session.py")
    install(session, runtime / "guest_session.py", 0o700)
    setup = server.with_name("guest_setup.py")
    install(setup, runtime / "guest_setup.py", 0o700)
    software_check = server.with_name("guest_software.py")
    install(software_check, runtime / "guest_software.py", 0o700)
    init = Path(__file__).with_name("init.py")
    install(init, root / "usr/sbin/init", 0o700)
    identities.update(
        guest_process=sha256(server),
        guest_session=sha256(session),
        guest_setup=sha256(setup),
        guest_software=sha256(software_check),
        init=sha256(init),
    )
    for name in ("tmp", "var/tmp", "var/cache/apt/archives", "var/lib/apt/lists"):
        directory = root / name
        for child in directory.iterdir():
            if child.is_symlink() or child.is_file():
                child.unlink()
            elif child.is_dir():
                shutil.rmtree(child)
    chrome = execute(root, "/usr/bin/" + installed_browsers[0], "--version")
    browser_redistributable = not any(
        name in ("google-chrome", "google-chrome-stable") for name in installed_browsers
    )
    node = execute(root, "/usr/local/bin/node", "--version")
    for directory in (
        root / "usr/local/lib/product-clients",
        root / "usr/local/lib/xdg-desktop-bridge",
    ):
        for cache in directory.rglob("__pycache__"):
            shutil.rmtree(cache)
    from image_timestamps import normalize_tree, normalize_inode_times

    installed_at = sources["installed_at"]
    installed_paths = normalize_tree(root, installed_at)
    candidate = output / "rootfs.building.ext4"
    with candidate.open("xb") as stream:
        stream.truncate(8 * 1024**3)
    subprocess.run(
        [
            "mkfs.ext4",
            "-q",
            "-F",
            "-m",
            "0",
            "-L",
            "cloudimg-rootfs",
            "-d",
            str(root),
            str(candidate),
        ],
        check=True,
        env={**os.environ, "E2FSPROGS_FAKE_TIME": str(installed_at)},
    )
    normalize_inode_times(candidate, installed_paths, installed_at)
    digest = sha256(candidate)
    image = output / ("rootfs-" + digest[:16] + ".ext4")
    if image.exists():
        raise FileExistsError(image)
    candidate.rename(image)
    image.chmod(0o444)
    manifest = {
        "schema_id": "lifeworld.native-guest-image",
        "image": image.name,
        "engine_version": "lifeworld-"
        + (
            Path(__file__).resolve().parents[2] / "engine" / "VERSION"
        ).read_text().strip(),
        "sha256": digest,
        "filesystem": "ext4",
        "architecture": "x86_64",
        "distribution": "Ubuntu 22.04",
        "python": "3.10",
        "node": node,
        "browser": chrome,
        "browser_redistributable": browser_redistributable,
        "uid": 1000,
        "gid": 1000,
        "home": "/home/user",
        "display": {"width": 1280, "height": 720, "depth": 24},
        "timezone": "Asia/Shanghai",
        "installed_at": installed_at,
        "source_sha256": identities,
        "source_lock_sha256": sha256(source_path),
        "harnesses": harnesses,
        "native_software": software,
        "desktop_corrections": {"xvfb": xvfb_correction},
        "packages": [
            dict(zip(("package", "version"), row.split("\t")))
            for row in versions.splitlines()
        ],
    }
    (output / "rootfs.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    print(
        json.dumps(
            {"image": str(image), "sha256": digest, "browser": chrome, "node": node}
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepared-root", required=True, type=Path)
    parser.add_argument("--harbor-root", required=True, type=Path)
    parser.add_argument("--guest-server", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    assemble(parser.parse_args())
