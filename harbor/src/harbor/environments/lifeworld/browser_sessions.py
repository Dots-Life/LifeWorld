"""Write the persona's site sign-in cookies into the closed browser profile.

Runs in the guest as trusted controller work (the agent shell is denied the
browser profile by the guest kernel), after the setup browser has closed and
before the Agent starts. Cookies arrive as JSON on stdin, never in argv,
environment or output: stdin is not part of the recorded process evidence.

Rows are inserted into Chrome's own ``Cookies`` SQLite store, using the
columns of the schema the installed Chrome created during the prewarm. The
value is stored in the plaintext ``value`` column with an empty
``encrypted_value``. Linux Chrome loads such rows with any password store
(basic "peanuts" key, libsecret or none), so delivery does not depend on which
keyring the desktop session happens to have; Chrome re-encrypts the row with
its own key the next time it updates it.

Each cookie is host-only on the exact product host (``__Host-`` prefix:
Secure, ``Path=/``, no Domain), HttpOnly and SameSite=Lax, matching what the
site itself sets after a login.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

# Windows epoch (1601-01-01) offset used by Chrome's cookie timestamps.
_CHROME_EPOCH_OFFSET_SEC = 11_644_473_600
# Chrome caps cookie lifetimes at 400 days; a remembered device stays well below.
LIFETIME_SEC = 180 * 86_400
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")
_NAME = re.compile(r"__Host-[A-Za-z0-9_-]{1,32}")
_VALUE = re.compile(r"[A-Za-z0-9_-]{16,128}")
_SAMESITE_LAX = 1
_SOURCE_SCHEME_SECURE = 2
_PRIORITY_MEDIUM = 1
_SOURCE_TYPE_HTTP = 1


def emit(stage, **fields):
    print(json.dumps({"stage": stage, **fields}, ensure_ascii=False), flush=True)


def browser_running(profile_root: Path) -> bool:
    marker = "--user-data-dir=" + str(profile_root)
    for directory in Path("/proc").glob("[0-9]*"):
        try:
            argv = (directory / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if not argv or not argv[0]:
            continue
        name = Path(argv[0].decode(errors="replace")).name
        if name in {"chrome", "chromium", "google-chrome", "chromium-browser"} and any(
            arg.decode(errors="replace") == marker for arg in argv
        ):
            return True
    return False


def cookie_store(profile_root: Path) -> Path:
    for relative in ("Default/Network/Cookies", "Default/Cookies"):
        candidate = profile_root / relative
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    try:
        entries = sorted(path.name for path in (profile_root / "Default").iterdir())[:80]
    except OSError as error:
        entries = [type(error).__name__]
    raise RuntimeError(
        "browser profile has no cookie store; prewarm did not run: Default="
        + json.dumps(entries)
    )


def validate(rows):
    if type(rows) is not list or not rows:
        raise ValueError("browser sessions must be a nonempty list")
    hosts = set()
    for row in rows:
        if (
            type(row) is not dict
            or set(row) != {"host", "name", "value"}
            or type(row["host"]) is not str
            or not _HOST.fullmatch(row["host"])
            or type(row["name"]) is not str
            or not _NAME.fullmatch(row["name"])
            or type(row["value"]) is not str
            or not _VALUE.fullmatch(row["value"])
        ):
            raise ValueError("invalid browser session row")
        if row["host"] in hosts:
            raise ValueError("duplicate browser session host")
        hosts.add(row["host"])
    return rows


def write(profile_root: Path, rows, *, now=None):
    rows = validate(rows)
    if browser_running(profile_root):
        raise RuntimeError("browser is running; its cookie store cannot be seeded")
    path = cookie_store(profile_root)
    stamp = int(((time.time() if now is None else now) + _CHROME_EPOCH_OFFSET_SEC) * 1e6)
    connection = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(cookies)")]
        required = {
            "creation_utc", "host_key", "top_frame_site_key", "name", "value",
            "encrypted_value", "path", "expires_utc", "is_secure", "is_httponly",
            "last_access_utc", "has_expires", "is_persistent", "priority",
            "samesite", "source_scheme", "source_port",
        }
        if not required <= set(columns):
            raise RuntimeError(
                "unsupported browser cookie store schema: missing "
                + ",".join(sorted(required - set(columns)))
            )
        connection.execute("BEGIN IMMEDIATE")
        for index, row in enumerate(rows):
            created = stamp + index
            values = {
                "creation_utc": created,
                "host_key": row["host"],
                "top_frame_site_key": "",
                "name": row["name"],
                "value": row["value"],
                "encrypted_value": b"",
                "path": "/",
                "expires_utc": created + LIFETIME_SEC * 1_000_000,
                "is_secure": 1,
                "is_httponly": 1,
                "last_access_utc": created,
                "has_expires": 1,
                "is_persistent": 1,
                "priority": _PRIORITY_MEDIUM,
                "samesite": _SAMESITE_LAX,
                "source_scheme": _SOURCE_SCHEME_SECURE,
                "source_port": 443,
                "last_update_utc": created,
                "source_type": _SOURCE_TYPE_HTTP,
                "has_cross_site_ancestor": 0,
            }
            unknown = [name for name in columns if name not in values]
            if unknown:
                raise RuntimeError("unsupported browser cookie columns: " + ",".join(unknown))
            connection.execute(
                "DELETE FROM cookies WHERE host_key = ? AND name = ?",
                (row["host"], row["name"]),
            )
            connection.execute(
                "INSERT INTO cookies (" + ",".join(columns) + ") VALUES ("
                + ",".join("?" for _ in columns) + ")",
                [values[name] for name in columns],
            )
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    os.chmod(path, 0o600)
    return [row["host"] for row in rows]


if __name__ == "__main__":
    arguments = json.loads(sys.argv[1])
    hosts = write(Path(arguments["profile_root"]), json.loads(sys.stdin.read()))
    emit("browser_sessions_written", hosts=hosts)
