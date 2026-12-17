"""Platform website protection tiers through the real public HTTP dispatcher."""

from contextlib import nullcontext
import hashlib
import hmac
from http.client import HTTPConnection
import json
import re
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.gui import site_protection
from lifeworld.server import http_api

HOST = "shop.test"
SAME_ORIGIN = {
    "Origin": "https://" + HOST,
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Content-Type": "application/json",
}
INDEX = b"<html><head><title>x</title></head><body><script src='/app.js'></script></body></html>"


class Protocol:
    def __init__(self):
        self.calls = []

    def is_query(self, name):
        return True

    def query(self, name, inputs):
        self.calls.append(name)
        return {"balance": 42}

    def operation_schemas(self):
        return {}


def make_state(protection):
    files = {
        "index.html": INDEX,
        "app.js": b'fetch("/app-api/shop/call")',
        "config.json": json.dumps({"app_id": "shop", "operations": []}).encode(),
    }
    package = SimpleNamespace(
        app_id="shop",
        display_name="丰安商城",
        client=SimpleNamespace(
            mode="static", assets=("app.js", "config.json"), entrypoint="index.html"
        ),
        client_file=lambda name: SimpleNamespace(read_bytes=lambda: files[name]),
    )
    if protection is not None:
        package.protection = protection
    protocol = Protocol()
    app = SimpleNamespace(
        _package_manifest=package, name="丰安商城", _snapshot_runtime=lambda: 1
    )
    # World time (seconds since epoch), advanced by tests through ``world_now``.
    world_now = [1_000_000]
    state = SimpleNamespace(
        world=SimpleNamespace(
            apps={"shop": app},
            clock=SimpleNamespace(
                iso=lambda: "2026-11-02T10:00:00+08:00",
                seconds=lambda: world_now[0],
            ),
            kernel=SimpleNamespace(faulted=False),
            ctx=SimpleNamespace(current_user_name="林知夏"),
        ),
        domain_apps={HOST: "shop"},
        app_interfaces={"shop": ("gui",)},
        allow_loopback_gui=False,
        environment_package=SimpleNamespace(
            app=lambda _: SimpleNamespace(gui_client={"kind": "website"})
        ),
        coordinator=SimpleNamespace(lifecycle=lambda *_, **__: nullcontext()),
        _durable_state=SimpleNamespace(needs_component_save=lambda _: False),
        sync=Mock(),
        _save=Mock(),
        _note_call=Mock(),
        svc=SimpleNamespace(renderer_protocol=lambda _: protocol),
    )
    state.protocol = protocol
    state.world_now = world_now
    return state


@pytest.fixture
def site(monkeypatch, request):
    monkeypatch.delenv("LIFEWORLD_SITE_PROTECTION", raising=False)
    servers = []

    def start(protection):
        state = make_state(protection)
        monkeypatch.setattr(http_api, "_get_state", lambda: state)
        server = http_api.CoordinatedThreadingHTTPServer(
            ("127.0.0.1", 0), http_api.PublicHandler, state
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        servers.append((server, thread))
        return Client(server.server_port), state

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class Client:
    def __init__(self, port):
        self.port = port
        self.cookie = ""

    def request(self, method, path, body=None, headers=None, cookie=True):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        sent = {"Host": HOST, **(headers or {})}
        if cookie and self.cookie:
            sent["Cookie"] = self.cookie
        raw = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        try:
            connection.request(method, path, body=raw, headers=sent)
            response = connection.getresponse()
            data = response.read()
            headers = {k.lower(): v for k, v in response.getheaders()}
            if "set-cookie" in headers:
                self.cookie = headers["set-cookie"].split(";", 1)[0]
            return response.status, headers, data
        finally:
            connection.close()

    def call(self, body=None, headers=None, cookie=True):
        return self.request(
            "POST",
            "/app-api/shop/call",
            body or {"operation": "home", "inputs": {}},
            {**SAME_ORIGIN, **(headers or {})},
            cookie,
        )


def answer(challenge, target):
    challenge_id, secret = challenge.split(".", 1)
    track = json.dumps([[0, 0], [target // 2, 140], [target, 420]], separators=(",", ":"))
    proof = hmac.new(
        secret.encode(), (challenge_id + "|" + track).encode(), hashlib.sha256
    ).hexdigest()
    return {"id": challenge_id, "t": track, "p": proof}


def meta(page, name):
    return re.search(rb'<meta name="' + name.encode() + rb'" content="([^"]+)"', page).group(1).decode()


def login(client, state):
    """What the login page's script does after a human drags the slider."""
    status, _, page = client.request("GET", "/passport/login?redirect=%2F")
    assert status == 200 and "丰安商城".encode() in page
    challenge = meta(page, "login-challenge")
    target = state.site_protection.challenges[challenge.split(".")[0]]["target"]
    status, headers, body = client.request(
        "POST", "/passport/login", {**answer(challenge, target), "redirect": "/"},
        {"Content-Type": "application/json"},
    )
    return status, headers, json.loads(body)


def sign(key, method, target, body, stamp, nonce):
    key_id, secret = key.split(".", 1)
    message = "\n".join(
        (method, target, str(stamp), nonce, hashlib.sha256(body).hexdigest())
    )
    return {
        "X-K": key_id,
        "X-T": str(stamp),
        "X-N": nonce,
        "X-S": hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest(),
    }


BODY = json.dumps({"operation": "home", "inputs": {}}).encode()


def test_absent_declaration_is_todays_site(site):
    client, state = site(None)
    status, _, page = client.request("GET", "/")
    assert status == 200 and page == INDEX.replace(b"<title>x</title>", "<title>丰安商城</title>".encode())
    assert client.call()[0] == 200
    assert client.request("GET", "/passport/login")[0] == 404
    assert client.call(headers={"Origin": "", "Sec-Fetch-Site": ""})[0] == 403


def test_kill_switch_forces_none(site, monkeypatch):
    client, state = site("strict")
    monkeypatch.setenv("LIFEWORLD_SITE_PROTECTION", "off")
    assert client.request("GET", "/")[0] == 200
    assert client.call()[0] == 200
    assert b"passport" not in client.request("GET", "/")[2]


def test_basic_requires_browser_session(site):
    client, state = site("basic")
    status, headers, _ = client.request("GET", "/")
    assert status == 302 and headers["location"].startswith("/passport/login?redirect=")
    # Forged browser headers without the session cookie.
    status, _, body = client.call()
    assert status == 401 and json.loads(body)["code"] == -101
    status, _, body = client.request("GET", "/config.json", headers=SAME_ORIGIN)
    assert status == 401
    assert state.protocol.calls == []
    # A wrong drag fails and burns the challenge.
    status, _, page = client.request("GET", "/passport/login")
    challenge = meta(page, "login-challenge")
    target = state.site_protection.challenges[challenge.split(".")[0]]["target"]
    bad = answer(challenge, min(target + 40, 260))
    status, _, _ = client.request("POST", "/passport/login", bad, {"Content-Type": "application/json"})
    assert status == 400 and client.cookie == ""
    status, headers, body = login(client, state)
    assert status == 200 and body["redirect"] == "/"
    cookie = headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie
    assert cookie.startswith("__Host-sid=") and "Path=/" in cookie
    status, _, page = client.request("GET", "/")
    assert status == 200 and b'<script src="/passport/sdk.js"></script>' in page
    assert b"request-token" not in page
    assert client.call()[0] == 200 and state.protocol.calls == ["home"]
    assert client.request("GET", "/config.json", headers=SAME_ORIGIN)[0] == 200
    # The existing same-origin check still applies with a session.
    assert client.call(headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    # Another site's session is not this site's session.
    assert client.call(cookie=False)[0] == 401


def test_signed_requires_page_signature_and_rejects_replay(site):
    client, state = site("signed")
    login(client, state)
    status, _, page = client.request("GET", "/")
    key = meta(page, "request-token")
    # Session cookie alone (e.g. exported from the browser) is not enough.
    status, _, body = client.call()
    assert status == 412 and json.loads(body) == {"code": -412, "message": "请求被拦截", "error": "请求被拦截"}
    headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_000, "n" * 20)
    assert client.call(BODY, headers)[0] == 200
    # Exact replay of the captured request.
    assert client.call(BODY, headers)[0] == 412
    # Tampered body with the captured signature.
    other = json.dumps({"operation": "orders", "inputs": {}}).encode()
    fresh = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_001, "m" * 20)
    assert client.call(other, fresh)[0] == 412
    # A page key does not work with another browser session.
    stranger = Client(client.port)
    login(stranger, state)
    headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_002, "k" * 20)
    assert stranger.call(BODY, headers)[0] == 412
    assert state.protocol.calls == ["home"]
    # The page script can refresh its key with the session.
    status, _, body = client.request("GET", "/passport/token")
    assert status == 200 and json.loads(body)["token"].count(".") == 1
    assert client.request("GET", "/passport/token", cookie=False)[0] == 401


def test_signed_rate_anomaly_requires_slider(site, monkeypatch):
    monkeypatch.setattr(site_protection.ProtectionStore, "rate_limit", 3)
    client, state = site("signed")
    login(client, state)
    key = meta(client.request("GET", "/")[2], "request-token")
    statuses = []
    for index in range(5):
        headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_000 + index, f"nonce{index:016d}")
        statuses.append(client.call(BODY, headers)[0])
    assert statuses[:3] == [200, 200, 200] and statuses[3:] == [429, 429]
    status, _, page = client.request("GET", "/")
    assert status == 200 and "安全验证".encode() in page and b"verify-challenge" in page
    challenge = meta(page, "verify-challenge")
    target = state.site_protection.challenges[challenge.split(".")[0]]["target"]
    assert client.request("POST", "/passport/verify", answer(challenge, target), {"Content-Type": "application/json"})[0] == 200
    headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_001_000, "after" + "0" * 16)
    assert client.call(BODY, headers)[0] == 200


def test_strict_login_needs_sms_code_shown_on_screen(site):
    client, state = site("strict")
    status, _, body = client.call()
    assert status == 403 and json.loads(body)["message"] == "请使用浏览器登录"
    status, headers, result = login(client, state)
    assert status == 200 and result["next"] == "sms" and "set-cookie" not in headers
    ticket = result["ticket"]
    status, _, body = client.request("POST", "/passport/sms/verify", {"ticket": ticket, "code": "000000"}, {"Content-Type": "application/json"})
    assert status == 400
    status, _, body = client.request("POST", "/passport/sms/send", {"ticket": ticket}, {"Content-Type": "application/json"})
    notice = json.loads(body)["notice"]
    status, headers, png = client.request("GET", notice)
    assert status == 200 and headers["content-type"] == "image/png" and png[:4] == b"\x89PNG"
    # The code is delivered visually only; the response bodies never contain it.
    code = state.site_protection.tickets[ticket]["code"]
    assert code.encode() not in body and code.encode() not in png
    status, headers, body = client.request("POST", "/passport/sms/verify", {"ticket": ticket, "code": code}, {"Content-Type": "application/json"})
    assert status == 200 and "set-cookie" in headers
    page = client.request("GET", "/")[2]
    key = meta(page, "request-token")
    assert client.call()[0] == 412
    headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_000, "s" * 20)
    assert client.call(BODY, headers)[0] == 200


def test_login_redirect_stays_on_site(site):
    client, state = site("basic")
    for target in ["https://evil.cn/", "//evil.cn", "/passport/login", "\\\\evil"]:
        status, _, page = client.request("GET", "/passport/login?redirect=" + target)
        assert b'data-redirect="/"' in page


def test_sdk_is_served_and_desktop_client_is_unaffected(site):
    client, state = site("strict")
    status, headers, body = client.request("GET", "/passport/sdk.js")
    assert status == 200 and headers["content-type"].startswith("text/javascript")
    assert b"/passport/" in body and b"lifeworld" not in body.lower()
    from lifeworld.gui.static_client import serve_client_api

    handler = SimpleNamespace(
        headers={"Content-Type": "application/json", "Content-Length": str(len(BODY))},
        rfile=__import__("io").BytesIO(BODY),
        _host_app=lambda _: "shop",
        _interface_allows_app=lambda *_: True,
        _json=Mock(),
        _404=Mock(),
    )
    assert serve_client_api(handler, state, "/gui/shop/_api/call", post=True, desktop_authorized=True)
    handler._json.assert_called_once_with({"balance": 42})


def test_no_platform_wording_in_protection_pages(site):
    client, state = site("strict")
    pages = [client.request("GET", "/passport/login")[2], client.request("GET", "/passport/sdk.js")[2]]
    for page in pages:
        lowered = page.lower()
        for word in (b"lifeworld", b"benchmark", b"agent", b"simulat", "模拟".encode(), "评测".encode()):
            assert word not in lowered


def test_package_schema_accepts_and_defaults_protection(tmp_path):
    from lifeworld.apps.package_schema import AppPackageError, site_protection_tier

    assert site_protection_tier(None, label="x") == "none"
    for value in ("none", "basic", "signed", "strict"):
        assert site_protection_tier(value, label="x") == value
    for value in ("", "high", 1, True):
        with pytest.raises(AppPackageError):
            site_protection_tier(value, label="x")


# ---- I-19: browser device sessions ----


def seeded(client, state):
    """What the controller writes into the browser profile at trial start."""
    rows = site_protection.seed_browser_sessions(state)["sessions"]
    assert [row["app_id"] for row in rows] == ["shop"]
    row = rows[0]
    assert row["host"] == HOST and row["name"] == "__Host-sid"
    client.cookie = row["name"] + "=" + row["value"]
    return row


def test_seeded_browser_opens_every_tier_without_login(site):
    for protection in ("basic", "signed", "strict"):
        client, state = site(protection)
        row = seeded(client, state)
        assert row["signed_in"] is True
        status, _, page = client.request("GET", "/")
        assert status == 200 and b"/passport/sdk.js" in page
        if protection == "basic":
            assert client.call()[0] == 200
        else:
            key = meta(page, "request-token")
            headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_000, "z" * 20)
            assert client.call(BODY, headers)[0] == 200
        # Without the cookie the terminal is still refused.
        assert client.call(cookie=False)[0] == (403 if protection == "strict" else 401)
        # Only a digest of the token is kept by the Engine.
        assert row["value"] not in json.dumps(
            [list(state.site_protection.sessions), str(state.site_protection.sessions)]
        )


def test_seeding_skips_unprotected_and_honours_kill_switch(site, monkeypatch):
    client, state = site(None)
    assert site_protection.seed_browser_sessions(state) == {"sessions": []}
    client, state = site("strict")
    monkeypatch.setenv("LIFEWORLD_SITE_PROTECTION", "off")
    assert site_protection.seed_browser_sessions(state) == {"sessions": []}
    assert site_protection.grant_browser_session(state, "shop") == {
        "app_id": "shop", "granted": False, "reason": "not_protected"
    }


def test_opt_out_requires_login_and_grant_signs_the_same_cookie_in(site):
    client, state = site("signed")
    state.environment_package.app = lambda _: SimpleNamespace(
        gui_client={"kind": "website"}, signed_in=False
    )
    row = seeded(client, state)
    assert row["signed_in"] is False
    status, headers, _ = client.request("GET", "/")
    assert status == 302 and "/passport/login" in headers["location"]
    assert client.call()[0] == 401
    # The user signs in on the Agent's behalf: no new cookie is needed.
    assert site_protection.grant_browser_session(state, "shop") == {
        "app_id": "shop", "granted": True, "reason": "signed_in"
    }
    assert client.request("GET", "/")[0] == 200
    assert client.cookie == "__Host-sid=" + row["value"]


def test_browser_login_reactivates_device_cookie_without_new_cookie(site):
    client, state = site("basic")
    state.environment_package.app = lambda _: SimpleNamespace(
        gui_client={"kind": "website"}, signed_in=False
    )
    row = seeded(client, state)
    status, headers, body = login(client, state)
    assert status == 200 and body["redirect"] == "/" and "set-cookie" not in headers
    assert client.cookie == "__Host-sid=" + row["value"]
    assert client.request("GET", "/")[0] == 200
    # A client without the device cookie gets an ordinary fresh session.
    other = Client(client.port)
    status, headers, _ = login(other, state)
    assert "set-cookie" in headers and other.cookie != client.cookie


def test_grant_without_delivered_cookie_reports_it(site):
    client, state = site("basic")
    assert site_protection.grant_browser_session(state, "shop") == {
        "app_id": "shop", "granted": False, "reason": "browser_not_provisioned"
    }
    assert site_protection.grant_browser_session(state, "missing")["reason"] == "not_protected"


def test_device_session_expiry_goes_dormant_and_grant_revives(site, monkeypatch):
    client, state = site("basic")
    seeded(client, state)
    protection = state.site_protection
    state.world_now[0] += site_protection.SESSION_IDLE_SEC["basic"] + 1
    assert client.request("GET", "/")[0] == 302
    assert len(protection.sessions) == 1
    assert site_protection.grant_browser_session(state, "shop")["granted"]
    assert client.request("GET", "/")[0] == 200


def test_idle_timeout_is_per_tier_in_world_time(site):
    assert site_protection.SESSION_IDLE_SEC == {
        "basic": 12 * 3600, "signed": 2 * 3600, "strict": 5 * 60
    }
    for protection, limit in site_protection.SESSION_IDLE_SEC.items():
        client, state = site(protection)
        seeded(client, state)
        # Host time is irrelevant: a frozen World never idles out.
        store = state.site_protection
        store.clock = lambda: 10**12
        assert client.request("GET", "/")[0] == 200
        # Activity within the limit keeps the session alive (sliding window).
        for _ in range(3):
            state.world_now[0] += limit - 1
            assert client.request("GET", "/")[0] == 200
        # The background change subscription is not activity.
        state.world_now[0] += limit - 1
        client.request("GET", "/app-api/shop/changes?views=%5B%5D", headers=SAME_ORIGIN)
        state.world_now[0] += 2
        status, headers, _ = client.request("GET", "/")
        assert status == 302 and headers["location"].startswith("/passport/login")


def test_strict_world_idle_expiry_shows_login_and_sms_then_grant_revives(site):
    client, state = site("strict")
    row = seeded(client, state)
    assert client.request("GET", "/")[0] == 200
    # Four World minutes later the bank is still signed in.
    state.world_now[0] += 4 * 60
    assert client.request("GET", "/")[0] == 200
    # Five World minutes without activity: signed out.
    state.world_now[0] += 5 * 60 + 1
    status, headers, _ = client.request("GET", "/?tab=1")
    assert status == 302
    assert headers["location"] == "/passport/login?redirect=%2F%3Ftab%3D1"
    # The browser's own API calls get the ordinary sign-in prompt the page
    # script follows (-101), not the terminal-facing 403.
    status, _, body = client.call()
    assert status == 401 and json.loads(body)["code"] == -101
    status, _, body = client.request("GET", "/config.json", headers=SAME_ORIGIN)
    assert status == 401 and json.loads(body)["code"] == -101
    # A client without the browser cookie is still refused as before.
    assert client.call(cookie=False)[0] == 403
    status, _, page = client.request("GET", "/passport/login?redirect=%2F")
    assert status == 200 and "5分钟无操作将自动退出".encode() in page
    status, headers, result = login(client, state)
    assert result["next"] == "sms"
    # Delegated sign-in (I-18 sign_in_on_my_computer) revives the same cookie.
    assert site_protection.grant_browser_session(state, "shop")["granted"]
    assert client.request("GET", "/")[0] == 200
    assert client.cookie == "__Host-sid=" + row["value"]


def test_idle_world_time_survives_engine_restart(site, tmp_path):
    client, state = site("strict")
    state.state_path = tmp_path / "world-state"
    seeded(client, state)
    assert client.request("GET", "/")[0] == 200
    saved = json.loads((tmp_path / site_protection.SESSION_FILE).read_text())
    assert saved["schema"] == 2
    assert [r["last"] for r in saved["sessions"]] == [state.world_now[0]]
    # Restart three World minutes later: still signed in, and the World-time
    # activity stamp on disk is honoured rather than restarted.
    state.world_now[0] += 3 * 60
    del state.site_protection
    assert client.request("GET", "/")[0] == 200
    # Activity is written through (throttled), so a restart keeps it.
    state.world_now[0] += 4 * 60
    del state.site_protection
    assert client.request("GET", "/")[0] == 200
    state.world_now[0] += 5 * 60 + 1
    del state.site_protection
    assert client.request("GET", "/")[0] == 302
    # Idle across a restart without any request expires too.
    assert site_protection.grant_browser_session(state, "shop")["granted"]
    state.world_now[0] += 5 * 60 + 1
    del state.site_protection
    assert client.request("GET", "/")[0] == 302


def test_schema_1_session_file_still_loads(site, tmp_path):
    client, state = site("basic")
    state.state_path = tmp_path / "world-state"
    row = seeded(client, state)
    path = tmp_path / site_protection.SESSION_FILE
    value = json.loads(path.read_text())
    legacy = [{k: v for k, v in r.items() if k != "last"} for r in value["sessions"]]
    path.write_text(json.dumps({"schema": 1, "sessions": legacy}))
    del state.site_protection
    assert client.request("GET", "/")[0] == 200
    assert client.cookie == "__Host-sid=" + row["value"]


def test_session_cookie_is_long_lived(site):
    client, state = site("strict")
    status, headers, result = login(client, state)
    ticket = result["ticket"]
    client.request("POST", "/passport/sms/send", {"ticket": ticket}, {"Content-Type": "application/json"})
    code = state.site_protection.tickets[ticket]["code"]
    status, headers, _ = client.request(
        "POST", "/passport/sms/verify", {"ticket": ticket, "code": code},
        {"Content-Type": "application/json"},
    )
    assert status == 200
    assert "Max-Age=%d;" % site_protection.COOKIE_MAX_AGE_SEC in headers["set-cookie"]
    # Server-side World-time expiry still applies to an ordinary login session.
    state.world_now[0] += 5 * 60 + 1
    assert client.request("GET", "/")[0] == 302
    assert client.call()[0] == 403


def test_sessions_survive_engine_restart_and_reseed_revokes(site, tmp_path):
    client, state = site("strict")
    state.state_path = tmp_path / "world-state"
    row = seeded(client, state)
    assert client.request("GET", "/")[0] == 200
    saved = (tmp_path / site_protection.SESSION_FILE)
    assert oct(saved.stat().st_mode & 0o777) == "0o600"
    assert row["value"] not in saved.read_text()
    # A new Engine process: volatile store dropped, file kept.
    del state.site_protection
    assert client.request("GET", "/")[0] == 200
    page = client.request("GET", "/")[2]
    key = meta(page, "request-token")
    headers = sign(key, "POST", "/app-api/shop/call", BODY, 1_800_000_000_000, "r" * 20)
    assert client.call(BODY, headers)[0] == 200
    # Re-seeding replaces the device session; the old cookie stops working.
    old = client.cookie
    seeded(client, state)
    stale = Client(client.port)
    stale.cookie = old
    assert stale.request("GET", "/")[0] == 302
    # A corrupt file signs out; it never grants.
    saved.write_text("{")
    del state.site_protection
    assert client.request("GET", "/")[0] == 302


def test_privileged_route_seeds_sessions(site):
    from io import BytesIO

    client, state = site("basic")
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path = "/browser-sessions"
    handler.headers = {"Content-Length": "0"}
    handler.rfile = BytesIO(b"")
    sent = []
    handler._json = lambda value, status=200, **_: sent.append((status, value))
    handler._do_POST()
    status, value = sent[0]
    assert status == 200 and value["sessions"][0]["host"] == HOST
    client.cookie = "__Host-sid=" + value["sessions"][0]["value"]
    assert client.request("GET", "/")[0] == 200
    handler.headers = {"Content-Length": "2"}
    handler.rfile = BytesIO(b"{}")
    handler._do_POST()
    handler.headers = {"Content-Length": "9"}
    handler.rfile = BytesIO(b'{"x": 1} ')
    handler._do_POST()
    assert sent[-1][0] == 500 and "no parameters" in sent[-1][1]["error"]


def test_withdrawn_seeding_degrades_to_login_and_honest_delegation(site):
    from io import BytesIO

    client, state = site("strict")
    row = seeded(client, state)
    # The controller could not write the cookie: it withdraws the sessions.
    handler = object.__new__(http_api.PrivilegedHandler)
    handler.path = "/browser-sessions/withdraw"
    handler.headers = {"Content-Length": "0"}
    handler.rfile = BytesIO(b"")
    sent = []
    handler._json = lambda value, status=200, **_: sent.append((status, value))
    handler._do_POST()
    assert sent == [(200, {"withdrawn": 1})]
    # Even a client that somehow holds the old cookie is no longer signed in.
    assert client.request("GET", "/")[0] == 302
    client.cookie = ""
    assert client.request("GET", "/")[0] == 302
    assert client.call(cookie=False)[0] == 403
    # Delegated sign-in reports that the browser was never provisioned.
    assert site_protection.grant_browser_session(state, "shop") == {
        "app_id": "shop", "granted": False, "reason": "browser_not_provisioned"
    }
    assert row["value"] not in json.dumps(sent)


def test_task_signed_in_option_is_validated():
    from lifeworld.apps.package_schema import AppPackageError
    from lifeworld.task_package.compiler import _signed_in
    from lifeworld.task_package.preflight import APP_FIELDS

    assert "signed_in" in APP_FIELDS
    assert _signed_in({"interfaces": ["gui"]}, label="x") is True
    assert _signed_in({"interfaces": ["gui"], "signed_in": False}, label="x") is False
    for bad in ("no", 0, None):
        with pytest.raises(AppPackageError):
            _signed_in({"interfaces": ["gui"], "signed_in": bad}, label="x")
    with pytest.raises(AppPackageError):
        _signed_in({"interfaces": ["cli"], "signed_in": False}, label="x")


BROWSER_SCRIPT = r"""
const {chromium} = require(process.env.SITE_PROTECTION_PLAYWRIGHT_MODULE);
const [port, mode] = process.argv.slice(2);
(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.SITE_PROTECTION_CHROME || undefined,
    args: ['--host-resolver-rules=MAP shop.test 127.0.0.1', '--ignore-certificate-errors'],
  });
  const page = await browser.newPage({ignoreHTTPSErrors: true});
  const origin = 'https://shop.test:' + port;
  await page.goto(origin + '/');
  if (!page.url().includes('/passport/login')) throw Error('no login redirect: ' + page.url());
  async function drag(selector) {
    const image = await page.waitForSelector(selector + ' .pp-img img');
    await page.waitForFunction(img => img.complete && img.naturalWidth > 0, image);
    // A human finds the gap visually; the test reads it from the rendered pixels.
    const target = await page.evaluate(img => {
      const canvas = document.createElement('canvas');
      canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
      const ctx = canvas.getContext('2d'); ctx.drawImage(img, 0, 0);
      const row = ctx.getImageData(0, 75, canvas.width, 1).data;
      for (let x = 0; x < canvas.width; x++) {
        const [r, g, b] = [row[x * 4], row[x * 4 + 1], row[x * 4 + 2]];
        if (r === 40 && g === 40 && b === 40) return x - 2;
      }
      return -1;
    }, image);
    const knob = await (await page.$(selector + ' .pp-knob')).boundingBox();
    const x = knob.x + knob.width / 2, y = knob.y + knob.height / 2;
    await page.mouse.move(x, y); await page.mouse.down();
    await page.mouse.move(x + target, y, {steps: mode === 'jump' ? 1 : 12});
    await page.mouse.up();
  }
  await drag('#passport-login');
  if (mode === 'strict') {
    await page.click('.pp-send');
    const toast = await page.waitForSelector('.pp-toast img');
    await page.waitForFunction(img => img.complete && img.naturalWidth > 0, toast);
    const code = process.argv[4];
    await page.fill('.pp-input', await (await fetch('http://127.0.0.1:' + process.argv[5] + '/code')).text());
    await page.click('.pp-go');
  }
  await page.waitForURL(origin + '/');
  const text = await page.evaluate(async () => {
    const response = await fetch('/app-api/shop/call', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({operation: 'home', inputs: {}})});
    const second = await fetch('/app-api/shop/call', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({operation: 'home', inputs: {}})});
    return response.status + ':' + second.status + ':' + await response.text();
  });
  const cookies = await page.context().cookies();
  console.log(JSON.stringify({text, httpOnly: cookies.every(c => c.httpOnly && c.secure), jsCookie: await page.evaluate(() => document.cookie)}));
  await browser.close();
})().catch(error => { console.error(error); process.exit(1); });
"""


@pytest.mark.parametrize(
    "protection,mode",
    [("basic", "steps"), ("signed", "jump"), ("strict", "strict")],
)
def test_real_browser_completes_login_and_signed_calls(site, tmp_path, protection, mode):
    import os
    import ssl
    import subprocess
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    module = os.environ.get("SITE_PROTECTION_PLAYWRIGHT_MODULE")
    if not module:
        pytest.skip("Set SITE_PROTECTION_PLAYWRIGHT_MODULE for browser verification")
    client, state = site(protection)
    server = next(
        s for s in __import__("gc").get_objects()
        if isinstance(s, http_api.CoordinatedThreadingHTTPServer) and s.server_port == client.port
    )
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + HOST,
         "-keyout", str(tmp_path / "k.pem"), "-out", str(tmp_path / "c.pem"), "-days", "2"],
        check=True, capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)

    class Code(BaseHTTPRequestHandler):
        # Stands in for the user reading the code off the on-screen message.
        def do_GET(self):
            tickets = state.site_protection.tickets
            value = next((row["code"] for row in tickets.values() if row["code"]), "").encode()
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(value)))
            self.end_headers()
            self.wfile.write(value)

        def log_message(self, *args):
            pass

    oracle = ThreadingHTTPServer(("127.0.0.1", 0), Code)
    Thread(target=oracle.serve_forever, daemon=True).start()
    script = tmp_path / "browser.cjs"
    script.write_text(BROWSER_SCRIPT)
    try:
        result = subprocess.run(
            ["node", str(script), str(client.port), mode, "", str(oracle.server_port)],
            capture_output=True, text=True, timeout=120,
        )
    finally:
        oracle.shutdown()
    assert result.returncode == 0, result.stderr[-2000:]
    value = json.loads(result.stdout.strip().splitlines()[-1])
    assert value["text"].startswith("200:200:") and '"balance": 42' in value["text"]
    assert value["httpOnly"] and value["jsCookie"] == ""


SEEDED_SCRIPT = r"""
const {chromium} = require(process.env.SITE_PROTECTION_PLAYWRIGHT_MODULE);
const [profile, port] = process.argv.slice(2);
(async () => {
  const context = await chromium.launchPersistentContext(profile, {
    executablePath: process.env.SITE_PROTECTION_CHROME || undefined,
    headless: true,
    ignoreHTTPSErrors: true,
    ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain'],
    args: ['--host-resolver-rules=MAP shop.test 127.0.0.1, MAP other.shop.test 127.0.0.1',
           '--ignore-certificate-errors'],
  });
  const page = await context.newPage();
  const origin = 'https://shop.test:' + port;
  await page.goto(origin + '/');
  const url = page.url();
  const text = await page.evaluate(async () => {
    const body = JSON.stringify({operation: 'home', inputs: {}});
    const headers = {'Content-Type': 'application/json'};
    const a = await fetch('/app-api/shop/call', {method: 'POST', headers, body});
    const b = await fetch('/app-api/shop/call', {method: 'POST', headers, body});
    return a.status + ':' + b.status + ':' + await a.text();
  });
  const js = await page.evaluate(() => document.cookie);
  // Host-only: a sibling host on the same server is not sent the cookie.
  async function cookieSent(url) {
    const probe = await context.newPage();
    const seen = [];
    probe.on('request', request => seen.push(request.allHeaders()));
    await probe.goto(url).catch(() => null);  // the sibling host answers 404
    const headers = await seen[0];
    await probe.close();
    return headers.cookie || '';
  }
  const sent = [await cookieSent('https://other.shop.test:' + port + '/')];
  const own = [await cookieSent(origin + '/')];
  console.log(JSON.stringify({url, text, js, sibling: sent, own}));
  await context.close();
})().catch(error => { console.error(error); process.exit(1); });
"""


@pytest.mark.parametrize("protection", ["basic", "signed", "strict"])
def test_real_browser_seeded_profile_is_signed_in(site, tmp_path, protection):
    """I-19: the controller-written profile opens the site with no login page."""
    import os
    import ssl
    import subprocess
    import sys

    module = os.environ.get("SITE_PROTECTION_PLAYWRIGHT_MODULE")
    harbor = os.environ.get(
        "SITE_PROTECTION_HARBOR_SRC",
        str(Path(__file__).resolve().parents[2] / "harbor/src"),
    )
    writer = os.path.join(harbor, "harbor/environments/lifeworld/browser_sessions.py")
    if not module or not os.path.exists(writer):
        pytest.skip("Set SITE_PROTECTION_PLAYWRIGHT_MODULE and the dots-harbor source")
    client, state = site(protection)
    server = next(
        s for s in __import__("gc").get_objects()
        if isinstance(s, http_api.CoordinatedThreadingHTTPServer) and s.server_port == client.port
    )
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + HOST,
         "-keyout", str(tmp_path / "k.pem"), "-out", str(tmp_path / "c.pem"), "-days", "2"],
        check=True, capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    script = tmp_path / "seeded.cjs"
    script.write_text(SEEDED_SCRIPT)
    profile = tmp_path / "profile"
    # Prewarm: the real browser creates its own profile and cookie store.
    prewarm = tmp_path / "prewarm.cjs"
    prewarm.write_text(
        "const {chromium} = require(process.env.SITE_PROTECTION_PLAYWRIGHT_MODULE);"
        "(async () => { const c = await chromium.launchPersistentContext(process.argv[2], "
        "{executablePath: process.env.SITE_PROTECTION_CHROME || undefined, headless: true, "
        "ignoreDefaultArgs: ['--password-store=basic', '--use-mock-keychain']}); "
        "const page = await c.newPage(); await page.setContent('<title>x</title>'); "
        "await page.waitForTimeout(500); await c.close(); })()"
        ".catch(e => { console.error(e); process.exit(1); });"
    )
    result = subprocess.run(["node", str(prewarm), str(profile)], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    rows = site_protection.seed_browser_sessions(state)["sessions"]
    payload = json.dumps([{k: row[k] for k in ("host", "name", "value")} for row in rows])
    # The controller's trusted writer, exactly as dots-harbor runs it.
    result = subprocess.run(
        [sys.executable, "-I", writer, json.dumps({"profile_root": str(profile)})],
        input=payload, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0 and "browser_sessions_written" in result.stdout, result.stderr
    assert rows[0]["value"] not in result.stdout + result.stderr
    result = subprocess.run(
        ["node", str(script), str(profile), str(client.port)],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    value = json.loads(result.stdout.strip().splitlines()[-1])
    assert "/passport/login" not in value["url"] and value["url"].endswith("/")
    assert value["text"].startswith("200:200:") and '"balance": 42' in value["text"]
    assert value["js"] == "" and value["sibling"] == [""]
    assert value["own"][0] == "__Host-sid=" + rows[0]["value"]
    # The terminal, without the browser's cookie, is still refused.
    import http.client

    connection = http.client.HTTPSConnection(
        "127.0.0.1", client.port, timeout=5, context=ssl._create_unverified_context()
    )
    connection.request(
        "POST", "/app-api/shop/call", body=BODY, headers={"Host": HOST, **SAME_ORIGIN}
    )
    connection_status = connection.getresponse().status
    connection.close()
    assert connection_status == (403 if protection == "strict" else 401)


def test_engine_binding_for_delegated_login_uses_this_store(site):
    """I-18's ``ctx.grant_browser_session`` resolves to the I-19 grant."""
    client, state = site("strict")
    state.environment_package.app = lambda _: SimpleNamespace(
        gui_client={"kind": "website"}, signed_in=False
    )
    seeded(client, state)
    assert client.request("GET", "/")[0] == 302
    receipt = http_api.EngineState._grant_browser_session(state, "shop")
    assert receipt == {"app_id": "shop", "granted": True, "reason": "signed_in"}
    assert client.request("GET", "/")[0] == 200


@pytest.mark.parametrize("protection", ["basic", "signed", "strict"])
def test_english_security_ui_preserves_authentication(site, protection):
    client, state = site(protection)
    state.environment_package.desktop = {"locale": "en_US.UTF-8"}
    status, _, page = client.request("GET", "/passport/login")
    assert status == 200
    assert b'<html lang="en">' in page
    assert b"Sign in" in page and b"Account security" in page
    # Names belong to the product/person, not the platform translation table.
    assert "丰安商城".encode() in page
    assert "账号安全中心".encode() not in page
    assert meta(page, "login-challenge")
    status, _, body = client.call()
    assert status == (403 if protection == "strict" else 401)
    assert json.loads(body)["message"] == (
        "Please sign in using your browser" if protection == "strict" else "Not signed in"
    )
    status, _, body = client.request("GET", "/config.json")
    assert status == 403
    assert json.loads(body)["error"] == "Open this configuration from the product page"
    # The same slider/SMS flow remains necessary and works unchanged.
    status, _, result = login(client, state)
    assert status == 200
    assert result.get("next") == ("sms" if protection == "strict" else None)


def test_english_verification_failure_has_unchanged_error_code(site):
    client, state = site("strict")
    state.environment_package.desktop = {"locale": "en_GB.UTF-8"}
    status, _, body = client.request(
        "POST", "/passport/login", {"id": "invalid", "redirect": "/"},
        {"Content-Type": "application/json"},
    )
    assert status == 400
    assert json.loads(body) == {
        "code": -105,
        "message": "Verification failed. Please try again",
        "error": "Verification failed. Please try again",
    }


def test_explicit_chinese_locale_keeps_security_copy(site):
    client, state = site("basic")
    state.environment_package.desktop = {"locale": "zh_CN.UTF-8"}
    status, _, page = client.request("GET", "/passport/login")
    assert status == 200 and b'<html lang="zh-CN">' in page
    assert "欢迎回来".encode() in page
    assert json.loads(client.call()[2])["message"] == "账号未登录"
