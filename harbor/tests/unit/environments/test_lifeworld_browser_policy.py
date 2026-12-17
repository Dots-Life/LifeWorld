import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "adapters/lifeworld/desktop_apps/browser_policy.py"
)
_SPEC = importlib.util.spec_from_file_location("browser_policy", _SCRIPT)
assert _SPEC and _SPEC.loader
POLICY = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(POLICY)
_LAUNCH_C = _SCRIPT.with_name("browser_launch.c")
PROFILE_FLAGS = [
    "--disable-background-networking",
    "--disable-component-update",
    "--user-data-dir=/var/lib/chromium/profile",
]


@pytest.fixture(autouse=True)
def session_launcher(tmp_path, monkeypatch):
    """Stand-in for the setuid browser-launch entrypoint (I-18): it execs the
    vendor launcher with the fixed flags, as browser_launch.c does."""
    stub = tmp_path / "browser-launch"
    stub.write_text(
        "#!/usr/bin/env python3\nimport os,sys\n"
        f"flags={PROFILE_FLAGS!r}\n"
        "os.execv(sys.argv[1],[sys.argv[1],*flags,*sys.argv[2:]])\n"
    )
    stub.chmod(0o755)
    monkeypatch.setattr(POLICY, "SESSION_LAUNCHER", str(stub))
    return stub


def test_all_normal_launchers_keep_update_policy_after_reopen(tmp_path):
    binaries = tmp_path / "usr/bin"
    binaries.mkdir(parents=True)
    vendor = binaries / "google-chrome-stable"
    vendor.write_text(
        "#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n"
    )
    vendor.chmod(0o755)
    alias = binaries / "google-chrome"
    alias.symlink_to(vendor)
    original = vendor.read_bytes()
    assert len(POLICY.install_browser_policy(tmp_path)) == 2
    for entry in [vendor, alias]:
        for _ in range(2):
            output = subprocess.check_output(
                [str(entry), "--app=http://neighborhub.cn/"], text=True
            )
            arguments = json.loads(output)
            assert arguments == [*PROFILE_FLAGS, "--app=http://neighborhub.cn/"]
    for relative in (
        "etc/opt/chrome/policies/managed/managed_policy.json",
        "etc/chromium/policies/managed/managed_policy.json",
    ):
        assert json.loads((tmp_path / relative).read_text()) == {
            "DeveloperToolsAvailability": 2,
            "IncognitoModeAvailability": 1,
            "RemoteDebuggingAllowed": False,
        }
    for parent in ("etc/opt/chrome", "etc/chromium"):
        assert sorted(
            path.name for path in (tmp_path / parent / "policies/managed").iterdir()
        ) == ["managed_policy.json"]
    assert (
        vendor.with_name("google-chrome-stable.image-launcher").read_bytes() == original
    )
    before = {path: path.read_bytes() for path in [vendor, alias]}
    assert POLICY.install_browser_policy(tmp_path) == []
    assert before == {path: path.read_bytes() for path in [vendor, alias]}


def test_policy_preserves_vendor_target_for_direct_symlinks(tmp_path):
    binaries = tmp_path / "usr/bin"
    binaries.mkdir(parents=True)
    vendor = tmp_path / "opt/google/chrome/chrome"
    vendor.parent.mkdir(parents=True)
    vendor.write_text("vendor binary")
    launcher = binaries / "google-chrome"
    launcher.symlink_to(vendor)
    POLICY.install_browser_policy(tmp_path)
    assert vendor.read_text() == "vendor binary"
    assert str(vendor) in launcher.read_text()


def test_managed_launcher_rejects_debugging_and_sandbox_overrides(tmp_path):
    binaries = tmp_path / "usr/bin"
    binaries.mkdir(parents=True)
    vendor = binaries / "google-chrome"
    vendor.write_text("#!/bin/sh\nexit 0\n")
    vendor.chmod(0o755)
    POLICY.install_browser_policy(tmp_path)
    for argument in (
        "--remote-debugging-port=9222",
        "--remote-allow-origins=*",
        "--disable-web-security",
        "--no-sandbox",
        "--user-data-dir=/tmp/private-browser-profile",
    ):
        result = subprocess.run([str(vendor), argument], capture_output=True, text=True)
        assert result.returncode == 64
        assert "disabled" in result.stderr


def test_unexpected_backup_fails_before_any_change(tmp_path):
    binaries = tmp_path / "usr/bin"
    binaries.mkdir(parents=True)
    launcher = binaries / "chromium"
    launcher.write_text("original launcher")
    launcher.with_name("chromium.image-launcher").write_text("unowned backup")
    with pytest.raises(RuntimeError, match="Unexpected browser launcher backup"):
        POLICY.install_browser_policy(tmp_path)
    assert launcher.read_text() == "original launcher"


def test_policy_retires_the_legacy_managed_policy_filename(tmp_path):
    for parent in ("etc/opt/chrome", "etc/chromium"):
        legacy = tmp_path / parent / "policies/managed/lifeworld.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("{}\n")
    POLICY.install_browser_policy(tmp_path)
    for parent in ("etc/opt/chrome", "etc/chromium"):
        directory = tmp_path / parent / "policies/managed"
        assert sorted(path.name for path in directory.iterdir()) == [
            "managed_policy.json"
        ]


# The launcher actually found in the r200b guest image (I-20): managed, but
# written before the profile pin, so the browser used ~/.config/google-chrome.
STALE_R200B = (
    "#!/usr/bin/env bash\n"
    "# Image-managed browser: disable automatic update checks.\n"
    'for arg in "$@"; do\n'
    '  case "$arg" in\n'
    "    --remote-debugging*|--remote-allow-origins*|--disable-web-security*|--no-sandbox*) "
    "echo 'Managed browser debugging and sandbox overrides are disabled.' >&2; exit 64 ;;\n"
    "  esac\n"
    "done\n"
    "exec /opt/google/chrome/google-chrome --disable-background-networking "
    '--disable-component-update "$@"\n'
)


def test_stale_managed_launcher_is_rewritten_with_the_profile_pin(tmp_path):
    binaries = tmp_path / "usr/bin"
    binaries.mkdir(parents=True)
    vendor = tmp_path / "opt/google/chrome/google-chrome"
    vendor.parent.mkdir(parents=True)
    vendor.write_text(
        "#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n"
    )
    vendor.chmod(0o755)
    for name in ("google-chrome", "google-chrome-stable"):
        (binaries / name).write_text(STALE_R200B)
        (binaries / name).chmod(0o755)
    changed = POLICY.install_browser_policy(tmp_path)
    assert sorted(Path(p).name for p in changed) == ["google-chrome", "google-chrome-stable"]
    for name in ("google-chrome", "google-chrome-stable"):
        launcher = binaries / name
        text = launcher.read_text()
        assert f"exec {POLICY.SESSION_LAUNCHER} /opt/google/chrome/google-chrome " in text
        # The launcher execs the guest's absolute vendor path; run a copy that
        # points at this test root's vendor stub.
        runnable = tmp_path / ("run-" + name)
        runnable.write_text(text.replace("/opt/google/chrome/google-chrome", str(vendor)))
        runnable.chmod(0o755)
        launcher = runnable
        assert json.loads(subprocess.check_output([str(launcher), "x"], text=True)) == [
            *PROFILE_FLAGS,
            "x",
        ]
        # An agent cannot point the browser at another profile.
        refused = subprocess.run(
            [str(launcher), "--user-data-dir=/tmp/x"], capture_output=True, text=True
        )
        assert refused.returncode == 64
        assert oct((binaries / name).stat().st_mode & 0o777) == "0o755"
    # Idempotent once current; no vendor backups are invented.
    assert POLICY.install_browser_policy(tmp_path) == []
    assert not list(binaries.glob("*.image-launcher"))


def test_managed_target_reads_through_the_session_launcher(tmp_path):
    launcher = tmp_path / "google-chrome"
    launcher.write_text(POLICY._script(Path("/opt/google/chrome/google-chrome")))
    assert POLICY._managed_target(launcher) == Path("/opt/google/chrome/google-chrome")


def test_terminal_browser_starts_accept_only_window_options_and_addresses(tmp_path):
    """I-18: a terminal start runs in the desktop session and can read the
    profile, so it must not accept options that run code or export data."""
    harness = tmp_path / "check.c"
    harness.write_text(
        "#include <stdio.h>\n"
        "int lw_terminal_argument_allowed(const char *);\n"
        "int lw_forbidden_argument(const char *);\n"
        "int main(int c, char **v) { for (int i = 1; i < c; ++i)"
        " printf(\"%d%d\\n\", lw_terminal_argument_allowed(v[i]),"
        " lw_forbidden_argument(v[i])); return 0; }\n"
    )
    binary = tmp_path / "check"
    subprocess.run(
        ["cc", "-DLW_TEST_MODE", "-Wall", "-Wextra", "-Werror",
         str(_LAUNCH_C), str(harness), "-o", str(binary)],
        check=True,
    )
    allowed = [
        "--start-maximized", "--new-window", "https://chouti-notes.cn/",
        "--app=https://shijigo.cn/", "--window-size=1280,720", "--lang=zh-CN",
        "about:blank",
    ]
    rejected = [
        "--renderer-cmd-prefix=sh", "--utility-cmd-prefix=sh",
        "--load-extension=/tmp/x", "--log-net-log=/tmp/x", "--enable-logging",
        "file:///etc/passwd", "--app=javascript:alert(1)", "https://a.cn/ x",
        "--window-size=1,", "-e",
    ]
    forbidden = ["--user-data-dir=/tmp/x", "--remote-debugging-port=9222", "--no-sandbox"]
    output = subprocess.check_output(
        [str(binary), *allowed, *rejected, *forbidden], text=True
    ).split()
    assert output == ["10"] * len(allowed) + ["00"] * len(rejected) + ["01"] * len(forbidden)
