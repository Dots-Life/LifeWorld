"""Warm one owned browser session, then return an empty desktop to the user."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

TITLE = "New Tab"


def emit(stage, **fields):
    print(json.dumps({"stage": stage, **fields}, ensure_ascii=False), flush=True)


def owned_processes(group):
    rows = []
    for directory in Path("/proc").glob("[0-9]*"):
        try:
            pid = int(directory.name)
            if os.getpgid(pid) != group:
                continue
            status = dict(
                line.split(":", 1)
                for line in (directory / "status").read_text().splitlines()
                if ":" in line
            )
            rows.append(
                {
                    key: status.get(key, "").strip()
                    for key in ("Name", "Pid", "State", "VmRSS", "Threads")
                }
            )
        except (ProcessLookupError, FileNotFoundError, PermissionError):
            continue
    return rows


def visible_windows(pid):
    def search(name):
        command = [
            "xdotool",
            "search",
            "--all",
            "--onlyvisible",
            "--pid",
            str(pid),
        ]
        if name is not None:
            command.extend(["--name", name])
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.split()
        if result.returncode == 1 and not result.stderr.strip():
            return []
        if result.returncode == 1 and re.search(
            r"BadWindow|BadDrawable|unable to open display|Can.t open display",
            result.stderr,
        ):
            return None
        raise RuntimeError("Browser window query failed: " + result.stderr[-500:])

    titled = search(TITLE)
    if titled or titled is None:
        return titled
    # Chrome may expose the real page before its document title reaches X11, or
    # the managed command may open a browser-owned window first. A visible
    # window in this exact warmup process group is sufficient to prove render
    # startup; shutdown below still proves that every owned window disappears.
    return search(None)


COOKIE_STORES = ("Network/Cookies", "Cookies")
COOKIE_STORE_WAIT_SEC = 60


def profile_diagnostics(profile, process):
    """Where did this browser keep its profile? (I-19 seeding investigation)"""
    report = {"uid": os.getuid(), "gid": os.getgid()}
    try:
        info = profile.parent.stat()
        report["profile_root"] = {
            "uid": info.st_uid,
            "mode": oct(info.st_mode & 0o7777),
            "writable": os.access(profile.parent, os.W_OK),
        }
    except OSError as error:
        report["profile_root"] = type(error).__name__
    rows = []
    for directory in Path("/proc").glob("[0-9]*"):
        try:
            if os.getpgid(int(directory.name)) != process.pid:
                continue
            argv = (directory / "cmdline").read_bytes().split(b"\0")
            rows.append(
                {
                    "pid": int(directory.name),
                    "exe": os.readlink(directory / "exe"),
                    "argv": [
                        item.decode(errors="replace")[:160]
                        for item in argv
                        if item.startswith(b"--user-data-dir")
                        or item.startswith(b"--type")
                        or item is argv[0]
                    ][:4],
                }
            )
        except (OSError, ValueError):
            continue
    report["processes"] = rows[:12]
    home = Path.home()
    for candidate in (home / ".config/google-chrome", home / ".config/chromium"):
        if candidate.exists():
            try:
                report[str(candidate)] = sorted(p.name for p in candidate.iterdir())[:20]
            except OSError as error:
                report[str(candidate)] = type(error).__name__
    return report


def _has_cookie_table(path):
    if not path.is_file():
        return False
    import sqlite3

    try:
        connection = sqlite3.connect(
            "file:" + str(path) + "?mode=ro", uri=True, timeout=1
        )
        try:
            return connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookies'"
            ).fetchone() is not None
        finally:
            connection.close()
    except sqlite3.Error:
        return False


def wait_for_cookie_store(profile, process):
    """Keep the browser open until it has created its own cookie store.

    Site sign-in seeding writes into Chrome's Cookies SQLite after this
    browser closes; a window can appear before Chrome opens that database.
    """
    deadline = time.monotonic() + COOKIE_STORE_WAIT_SEC
    while True:
        # Chrome creates the file with only its `meta` table and adds the
        # `cookies` table moments later; seeding needs the table (R202c).
        found = [name for name in COOKIE_STORES if _has_cookie_table(profile / name)]
        if found:
            emit("cookie_store_ready", store=found[0])
            return
        if process.poll() is not None or time.monotonic() >= deadline:
            try:
                listing = sorted(path.name for path in profile.iterdir())[:80]
            except OSError as error:
                listing = [type(error).__name__]
            emit(
                "cookie_store_missing",
                profile=str(profile),
                entries=listing,
                diagnostics=profile_diagnostics(profile, process),
            )
            return
        time.sleep(0.25)


def purge_prewarm_history(profile: Path, prewarm_uri: str) -> int:
    """Remove prewarm file:// URL rows from Chromium History SQLite before handoff."""
    history = profile / "History"
    if not history.is_file():
        return 0
    connection = sqlite3.connect(str(history), timeout=5)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "urls" not in tables:
            return 0
        url_ids = [
            row[0]
            for row in connection.execute(
                "SELECT id FROM urls WHERE url = ? OR url LIKE 'file://%/.browser-start-%.html'",
                (prewarm_uri,),
            ).fetchall()
        ]
        if not url_ids:
            return 0
        placeholders = ",".join("?" for _ in url_ids)
        if "visits" in tables:
            visit_ids = [
                row[0]
                for row in connection.execute(
                    f"SELECT id FROM visits WHERE url IN ({placeholders})", url_ids
                ).fetchall()
            ]
            if visit_ids:
                v_placeholders = ",".join("?" for _ in visit_ids)
                for vtable in ("visit_source", "content_annotations", "context_annotations"):
                    if vtable in tables:
                        col = "id" if vtable == "visit_source" else "visit_id"
                        try:
                            connection.execute(
                                f"DELETE FROM {vtable} WHERE {col} IN ({v_placeholders})",
                                visit_ids,
                            )
                        except sqlite3.Error:
                            pass
            connection.execute(
                f"DELETE FROM visits WHERE url IN ({placeholders})", url_ids
            )
        if "keyword_search_terms" in tables:
            connection.execute(
                f"DELETE FROM keyword_search_terms WHERE url_id IN ({placeholders})",
                url_ids,
            )
        if "segments" in tables:
            seg_ids = [
                row[0]
                for row in connection.execute(
                    f"SELECT id FROM segments WHERE url_id IN ({placeholders})", url_ids
                ).fetchall()
            ]
            if seg_ids and "segment_usage" in tables:
                s_placeholders = ",".join("?" for _ in seg_ids)
                connection.execute(
                    f"DELETE FROM segment_usage WHERE segment_id IN ({s_placeholders})",
                    seg_ids,
                )
            connection.execute(
                f"DELETE FROM segments WHERE url_id IN ({placeholders})", url_ids
            )
        connection.execute(f"DELETE FROM urls WHERE id IN ({placeholders})", url_ids)
        connection.commit()
        return len(url_ids)
    finally:
        connection.close()


def warm(argv, *, profile, log):
    if not os.environ.get("DISPLAY"):
        raise RuntimeError("Browser prewarm requires DISPLAY")
    log.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(
        prefix=".browser-start-", suffix=".html", dir=log.parent
    )
    page = Path(name)
    with os.fdopen(handle, "w") as stream:
        stream.write(
            '<!doctype html><meta charset="utf-8"><title>' + TITLE + "</title>"
        )
    process = None
    try:
        with log.open("wb") as output:
            process = subprocess.Popen(
                [arg.replace("{url}", page.as_uri()) for arg in argv],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )
        emit("browser_started", pid=process.pid)
        last_report = 0.0
        while True:
            if process.poll() is not None:
                raise RuntimeError(
                    "Browser exited before rendering: " + str(process.returncode)
                )
            try:
                windows = visible_windows(process.pid)
            except subprocess.TimeoutExpired:
                windows = []
                emit("window_query_delayed", processes=owned_processes(process.pid))
            if windows:
                emit("browser_rendered", windows=windows)
                break
            now = time.monotonic()
            if now - last_report >= 10:
                emit("browser_waiting", processes=owned_processes(process.pid))
                last_report = now
            time.sleep(0.25)
        wait_for_cookie_store(profile, process)
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            # Reap every process in our warmup group. No agent work has started.
            for row in owned_processes(process.pid):
                try:
                    os.kill(int(row["Pid"]), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            # The window server must acknowledge disappearance before handoff.
            close_deadline = time.monotonic() + 10
            while visible_windows(process.pid) != []:
                if time.monotonic() >= close_deadline:
                    raise RuntimeError(
                        "Warmup browser window survived process shutdown"
                    )
                time.sleep(0.1)
            emit("browser_closed", returncode=process.returncode)
        page.unlink(missing_ok=True)
    # A setup-only termination must not create a crashed-session restore banner.
    preferences = profile / "Preferences"
    if preferences.exists():
        value = json.loads(preferences.read_text())
        value.setdefault("profile", {}).update(exit_type="Normal", exited_cleanly=True)
        preferences.write_text(json.dumps(value, ensure_ascii=False) + "\n")
    purged = purge_prewarm_history(profile, page.as_uri())
    # Remove setup-only startup log once prewarm succeeds so it does not linger in ~/.cache.
    log.unlink(missing_ok=True)
    emit("desktop_handoff_ready", purged_history_urls=purged)


if __name__ == "__main__":
    args = json.loads(sys.argv[1])
    warm(args["argv"], profile=Path(args["profile"]), log=Path(args["log"]))
