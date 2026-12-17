#!/usr/bin/env python3
"""Install image-managed Chrome launchers for every ordinary desktop entry."""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path


_MARKER = "# Image-managed browser: disable automatic update checks."
_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
_FLAGS = ("--disable-background-networking", "--disable-component-update")
# The guest kernel's private-path allow-list pins this physical directory
# (experiments/unified_time/linux-6.16-controlled-gateway.patch); changing it
# requires a kernel rebuild. Kept in sync with harbor_cua.guest_paths.
_USER_DATA_DIR = "/var/lib/chromium/profile"
# Setuid entrypoint built from browser_launch.c (v3.6 I-18): a terminal start
# enters the desktop session so the browser can read its own profile.
SESSION_LAUNCHER = "/usr/local/libexec/browser-launch"
_POLICY_DIRECTORIES = (
    "etc/opt/chrome/policies/managed",
    "etc/chromium/policies/managed",
)
_POLICY_NAME = "managed_policy.json"
_LEGACY_POLICY_NAME = "lifeworld.json"
_REJECTED_PREFIXES = (
    "--remote-debugging",
    "--remote-allow-origins",
    "--disable-web-security",
    "--no-sandbox",
    "--user-data-dir",
)


def _managed(path: Path) -> bool:
    with path.open("rb") as source:
        return _MARKER.encode() in source.read(160)


def install_browser_policy(root: Path = Path("/")) -> list[str]:
    """Preserve vendor executables and make GUI, xdg-open and CLI agree.

    Resolve all alias targets before changing any launcher. A regular vendor
    launcher is kept in the same directory, preserving its relative resources.
    Existing installations are idempotent; unexpected backup collisions fail.
    The root argument exists for isolated installer tests, never as a fallback.
    """
    launchers = [root / "usr/bin" / name for name in _NAMES]
    # A launcher installed by an older version of this policy keeps its vendor
    # target but is rewritten whenever its content differs from the current
    # script: trusting the marker alone kept a pre-profile-pin launcher in
    # every later image (v3.6 I-20).
    stale = {}
    for path in launchers:
        if path.is_file() and not path.is_symlink() and _managed(path):
            target = _managed_target(path)
            if _script(target) != path.read_text(encoding="utf-8"):
                stale[path] = target
    candidates = [path for path in launchers if path.is_file() and not _managed(path)]
    originals = {path: path.resolve() for path in candidates}
    # Debian/Ubuntu xtradeb's /usr/bin/chromium shell wrapper checks
    # `grep 'sse3|pni' /proc/cpuinfo`, which fails under User-Mode Linux where
    # /proc/cpuinfo omits host SIMD flags even though the x86_64 CPU executes
    # SSE3 natively. Target the real Chromium ELF directly when present.
    direct_binaries = {
        "chromium": root / "usr/lib/chromium/chromium",
        "chromium-browser": root / "usr/lib/chromium-browser/chromium-browser",
    }
    direct_targets = {
        path: Path("/") / direct.relative_to(root)
        for path in candidates
        if (direct := direct_binaries.get(path.name)) is not None and direct.is_file()
    }
    backups = {
        path: path.with_name(path.name + ".image-launcher")
        for path in candidates
        if not path.is_symlink() and path not in direct_targets
    }
    for backup in backups.values():
        if backup.exists() or backup.is_symlink():
            raise RuntimeError(f"Unexpected browser launcher backup: {backup}")
    scripts = dict((path, _script(target)) for path, target in stale.items())
    for path, original in originals.items():
        if path in direct_targets:
            target = direct_targets[path]
        else:
            target = backups.get(original, original)
        scripts[path] = _script(target)
    for path, backup in backups.items():
        path.rename(backup)
    for path, source in scripts.items():
        temporary = path.with_name(path.name + ".policy-tmp")
        with temporary.open("x", encoding="utf-8") as target:
            target.write(source)
        temporary.chmod(0o755)
        os.replace(temporary, path)
    _install_policy(root)
    return [str(path) for path in [*stale, *candidates]]


def _managed_target(path: Path) -> Path:
    """The vendor executable a managed launcher execs."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("exec "):
            words = shlex.split(line[5:])
            if words and words[0] == SESSION_LAUNCHER and len(words) > 1:
                words = words[1:]
            if words and words[0].startswith("/"):
                return Path(words[0])
    raise RuntimeError(f"Managed browser launcher has no exec target: {path}")


def _script(target: Path) -> str:
    return (
            "#!/usr/bin/env bash\n"
            + _MARKER
            + "\n"
            + 'for arg in "$@"; do\n'
            + '  case "$arg" in\n'
            + "    "
            + "|".join(prefix + "*" for prefix in _REJECTED_PREFIXES)
            + ") echo 'Managed browser debugging and sandbox overrides are disabled.' >&2; exit 64 ;;\n"
            + "  esac\n"
            + "done\n"
            + "exec "
            + SESSION_LAUNCHER
            + " "
            + shlex.quote(str(target))
            + ' "$@"\n'
    )


def _install_policy(root: Path) -> None:
    policy = {
        "DeveloperToolsAvailability": 2,
        "RemoteDebuggingAllowed": False,
        "IncognitoModeAvailability": 1,
    }
    for parent in _POLICY_DIRECTORIES:
        directory = root / parent
        # Prepared roots assembled before the neutral filename keep the old
        # file; Chrome would merge both, so retire it rather than leave a trace.
        (directory / _LEGACY_POLICY_NAME).unlink(missing_ok=True)
        target = directory / _POLICY_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name("." + target.name + ".tmp")
        temporary.write_text(
            json.dumps(policy, sort_keys=True, separators=(",", ":")) + "\n"
        )
        temporary.chmod(0o644)
        os.replace(temporary, target)


if __name__ == "__main__":
    install_browser_policy()
