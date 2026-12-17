"""I-19: the persona's browser starts signed in to its protected websites."""

import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from harbor.environments.lifeworld import browser_sessions
from harbor.environments.lifeworld.engine_runtime import EngineHttpError
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.models.trial.outcome import WorldEngineFaultError

SCHEMA = (
    "CREATE TABLE cookies(creation_utc INTEGER NOT NULL,host_key TEXT NOT NULL,"
    "top_frame_site_key TEXT NOT NULL,name TEXT NOT NULL,value TEXT NOT NULL,"
    "encrypted_value BLOB NOT NULL,path TEXT NOT NULL,expires_utc INTEGER NOT NULL,"
    "is_secure INTEGER NOT NULL,is_httponly INTEGER NOT NULL,"
    "last_access_utc INTEGER NOT NULL,has_expires INTEGER NOT NULL,"
    "is_persistent INTEGER NOT NULL,priority INTEGER NOT NULL,"
    "samesite INTEGER NOT NULL,source_scheme INTEGER NOT NULL,"
    "source_port INTEGER NOT NULL,last_update_utc INTEGER NOT NULL,"
    "source_type INTEGER NOT NULL,has_cross_site_ancestor INTEGER NOT NULL)"
)
TOKEN = "A" * 43
ROW = {"host": "shop.fengan.cn", "name": "__Host-sid", "value": TOKEN}


def profile(tmp_path):
    root = tmp_path / "profile"
    (root / "Default").mkdir(parents=True)
    connection = sqlite3.connect(root / "Default" / "Cookies")
    connection.execute(SCHEMA)
    connection.execute(
        "CREATE UNIQUE INDEX cookies_unique_index ON cookies(host_key, "
        "top_frame_site_key, has_cross_site_ancestor, name, path, source_scheme, "
        "source_port)"
    )
    connection.commit()
    connection.close()
    return root


def test_writer_inserts_host_only_secure_httponly_lax_cookie(tmp_path):
    root = profile(tmp_path)
    assert browser_sessions.write(root, [ROW]) == ["shop.fengan.cn"]
    # Idempotent per host: a re-seed replaces the row.
    browser_sessions.write(root, [{**ROW, "value": "B" * 43}])
    rows = sqlite3.connect(root / "Default" / "Cookies").execute(
        "SELECT host_key, name, value, encrypted_value, path, is_secure, "
        "is_httponly, samesite, source_scheme, is_persistent FROM cookies"
    ).fetchall()
    assert rows == [
        ("shop.fengan.cn", "__Host-sid", "B" * 43, b"", "/", 1, 1, 1, 2, 1)
    ]
    assert oct((root / "Default" / "Cookies").stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize(
    "row",
    [
        {**ROW, "host": ".fengan.cn"},
        {**ROW, "host": "shop.fengan.cn/x"},
        {**ROW, "name": "sid"},
        {**ROW, "value": "short"},
        {**ROW, "value": "x;y" * 10},
        {**ROW, "domain": "fengan.cn"},
    ],
)
def test_writer_rejects_anything_but_an_exact_host_cookie(tmp_path, row):
    with pytest.raises(ValueError):
        browser_sessions.write(profile(tmp_path), [row])


def test_writer_requires_a_closed_prewarmed_profile(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="no cookie store"):
        browser_sessions.write(tmp_path, [ROW])
    monkeypatch.setattr(browser_sessions, "browser_running", lambda _: True)
    with pytest.raises(RuntimeError, match="running"):
        browser_sessions.write(profile(tmp_path), [ROW])


def seeding_environment(tmp_path, response):
    environment = object.__new__(LifeWorldCuaEnvironment)
    environment._engine = SimpleNamespace(
        request_privileged=AsyncMock(side_effect=[response])
        if isinstance(response, BaseException)
        else AsyncMock(return_value=response)
    )
    environment._native = object()
    environment._native_environment = lambda env: dict(env or {})
    environment.trial_paths = SimpleNamespace(trial_dir=tmp_path)
    environment.logger = SimpleNamespace(warning=lambda *_: None)
    return environment


@pytest.mark.asyncio
async def test_seeding_delivers_cookies_over_stdin_as_trusted_work(tmp_path):
    sessions = [
        {"app_id": "shop", "host": "shop.fengan.cn", "name": "__Host-sid",
         "value": TOKEN, "signed_in": True},
        {"app_id": "bank", "host": "bank.fengan.cn", "name": "__Host-sid",
         "value": "C" * 43, "signed_in": False},
    ]
    environment = seeding_environment(tmp_path, {"sessions": sessions})
    receipt = SimpleNamespace(
        return_code=0, stdout='{"stage": "browser_sessions_written"}\n', stderr=""
    )
    with patch(
        "harbor.environments.lifeworld.native_execution.execute",
        AsyncMock(return_value=receipt),
    ) as execute:
        await environment._seed_browser_sessions()
    environment._engine.request_privileged.assert_awaited_once_with(
        "POST", "/browser-sessions", body={}
    )
    command = execute.call_args.args[1]
    kwargs = execute.call_args.kwargs
    assert kwargs["unrestricted_work"] is True
    # Cookie values travel only on stdin, never in argv.
    assert TOKEN not in command and "C" * 43 not in command
    assert json.loads(kwargs["stdin"]) == [
        {"host": "shop.fengan.cn", "name": "__Host-sid", "value": TOKEN},
        {"host": "bank.fengan.cn", "name": "__Host-sid", "value": "C" * 43},
    ]
    assert json.loads(shlex.split(command)[-1]) == {
        "profile_root": "/var/lib/chromium/profile"
    }
    published = (tmp_path / "browser-sessions.json").read_text()
    assert TOKEN not in published and json.loads(published)["sessions"][1] == {
        "app_id": "bank", "host": "bank.fengan.cn", "signed_in": False
    }


@pytest.mark.asyncio
async def test_seeding_without_protected_sites_writes_nothing(tmp_path):
    environment = seeding_environment(tmp_path, {"sessions": []})
    with patch(
        "harbor.environments.lifeworld.native_execution.execute", AsyncMock()
    ) as execute:
        await environment._seed_browser_sessions()
    execute.assert_not_awaited()
    assert json.loads((tmp_path / "browser-sessions.json").read_text()) == {
        "sessions": []
    }


@pytest.mark.asyncio
async def test_seeding_tolerates_an_older_engine_only(tmp_path):
    old = EngineHttpError(
        "World Engine privileged request POST /browser-sessions failed: "
        '{"error": "unknown path: /browser-sessions"}'
    )
    environment = seeding_environment(tmp_path, old)
    await environment._seed_browser_sessions()
    assert not (tmp_path / "browser-sessions.json").exists()
    environment = seeding_environment(tmp_path, EngineHttpError("500 boom"))
    with pytest.raises(EngineHttpError):
        await environment._seed_browser_sessions()
    environment = seeding_environment(tmp_path, {"sessions": [{"app_id": "x"}]})
    with pytest.raises(WorldEngineFaultError):
        await environment._seed_browser_sessions()


@pytest.mark.asyncio
async def test_seeding_failure_in_guest_degrades_to_login(tmp_path):
    environment = seeding_environment(
        tmp_path,
        {"sessions": [{"app_id": "shop", "host": "shop.fengan.cn",
                       "name": "__Host-sid", "value": TOKEN, "signed_in": True}]},
    )
    failed = SimpleNamespace(return_code=1, stdout="", stderr="no cookie store")
    with patch(
        "harbor.environments.lifeworld.native_execution.execute",
        AsyncMock(return_value=failed),
    ):
        await environment._seed_browser_sessions()
    assert environment._engine.request_privileged.await_args_list[-1].args == (
        "POST", "/browser-sessions/withdraw"
    )
    published = json.loads((tmp_path / "browser-sessions.json").read_text())
    assert published["degraded"] is True and "no cookie store" in published["reason"]
    assert published["sessions"] == [
        {"app_id": "shop", "host": "shop.fengan.cn", "signed_in": False}
    ]
    assert TOKEN not in (tmp_path / "browser-sessions.json").read_text()


READ = r"""
const {chromium} = require(process.env.SITE_PROTECTION_PLAYWRIGHT_MODULE);
(async () => {
  const context = await chromium.launchPersistentContext(process.argv[2], {
    executablePath: process.env.SITE_PROTECTION_CHROME || undefined,
    headless: true,
    // The guest Chrome chooses its own password store; do not force "basic".
    ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain'],
  });
  console.log(JSON.stringify(await context.cookies()));
  await context.close();
})().catch(error => { console.error(error); process.exit(1); });
"""


def test_real_chrome_loads_the_written_cookie(tmp_path):
    """The writer's rows are what Chrome's own cookie store yields."""
    module = os.environ.get("SITE_PROTECTION_PLAYWRIGHT_MODULE")
    if not module:
        pytest.skip("Set SITE_PROTECTION_PLAYWRIGHT_MODULE for browser verification")
    script = tmp_path / "read.cjs"
    script.write_text(READ)
    root = tmp_path / "profile"
    # A real prewarm creates the store with the installed Chrome's schema.
    first = subprocess.run(
        ["node", str(script), str(root)], capture_output=True, text=True, timeout=120
    )
    assert first.returncode == 0, first.stderr[-2000:]
    browser_sessions.write(root, [ROW])
    result = subprocess.run(
        ["node", str(script), str(root)], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr[-2000:]
    cookies = json.loads(result.stdout.strip().splitlines()[-1])
    assert [
        {k: c[k] for k in ("name", "value", "domain", "path", "httpOnly", "secure", "sameSite")}
        for c in cookies
    ] == [
        {"name": "__Host-sid", "value": TOKEN, "domain": "shop.fengan.cn", "path": "/",
         "httpOnly": True, "secure": True, "sameSite": "Lax"}
    ]
