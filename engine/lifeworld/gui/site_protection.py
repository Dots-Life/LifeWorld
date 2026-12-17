"""Platform-level website protection tiers (v3.6 F-1).

Every App website inherits this layer; an App only declares a tier in its
``app.json`` (``protection``). Absent means ``none`` and leaves the website
exactly as before: public pages and the existing same-origin JSON check.

``basic``   an HttpOnly, Secure, SameSite cookie session obtained through the
            site's login page (slider verification) is required for page data
            and ``/app-api``. Without it documents redirect to the login page
            and JSON answers 401.
``signed``  additionally, every ``/app-api`` request carries a signature that
            the page script computes from a per-page key (method, target, a
            nonce and the body digest). Missing, forged or replayed signatures
            answer 412 ``{"code":-412,"message":"请求被拦截"}``. Anomalous request
            rates require the slider again (429 for JSON, a 200 slider page for
            documents).
``strict``  ``signed`` plus a one-time SMS-style code at login; requests without
            a browser session answer 403 "请使用浏览器登录".

Session cookies live only in the browser profile, which agent shells cannot
read (guest kernel private-path list). The Engine keeps SHA-256 digests of
session tokens, persisted beside the World state (``site-sessions.json``) so an
Engine restart does not sign the browser out. Trusted installed desktop clients
(``/app-client``), the privileged port, Actors and verifiers do not use these
routes and are unaffected.

Browser device sessions (I-19): like a real user's computer, the persona's
browser starts signed in to the protected sites installed on the desktop. At
trial start the controller calls ``seed_browser_sessions`` (privileged
``POST /browser-sessions``) and writes one device cookie per protected website
into the closed Chrome profile as trusted controller work, before the Agent
starts. A Task can install a protected App with ``"signed_in": false``; its
device cookie is then delivered dormant, the site asks for a login, and a
later login from that browser (slider/SMS, or ``grant_browser_session`` when
the user signs in on the Agent's behalf) re-activates that same cookie. No
cookie has to be delivered into a running browser.

Session idle timeouts are per tier (``SESSION_IDLE_SEC``) and are measured in
World time, the simulated clock of the persona's life, not host wall time: the
World can fast-forward hours in seconds, and "inactivity" belongs to the
user's world. A ``strict`` (bank) session therefore lapses after a few World
minutes without activity on that site, like real online banking; the next page
asks for the login (and SMS) again, and delegated login revives it. Last
activity is persisted in World seconds, so idle time survives Engine restarts.

``LIFEWORLD_SITE_PROTECTION=off`` forces every App to ``none`` (rollback switch;
no Task recompilation required).

This raises the bar realistically; it is not an unbreakable identity system.
A client that reimplements the page script and the slider can still pass, as
with real sites.
"""

from __future__ import annotations

from collections import deque
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
from threading import Lock
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from lifeworld.gui.product_locale import language, public_message

TIERS = ("none", "basic", "signed", "strict")
SIGNED_TIERS = frozenset({"signed", "strict"})
COOKIE = "__Host-sid"
ROUTE_PREFIX = "/passport/"
SDK_PATH = "/passport/sdk.js"

# Session idle timeout per tier, in World seconds (see module docstring).
#   strict  5 min:  online banking / finance; real banks sign out after a few
#                   minutes without activity and require login + SMS again.
#   signed  2 h:    commerce with request signing; mid-length sessions.
#   basic   12 h:   ordinary community/content sites; effectively a day.
# Only requests that reflect use of the site (pages, page data, API calls,
# passport routes) count as activity; the page's background change
# subscription does not.
SESSION_IDLE_SEC = {
    "basic": 12 * 3600,
    "signed": 2 * 3600,
    "strict": 5 * 60,
}
# Last activity is written to disk at most this often (World seconds) while a
# session is in use; state changes (login, grant, expiry) are written at once.
ACTIVITY_PERSIST_SEC = 30
# Browser-side cookie lifetime. Expiry is enforced by the Engine in World time;
# the cookie itself is long-lived like a remembered device and matches the
# controller-delivered device cookie (dots-harbor browser_sessions.LIFETIME_SEC).
COOKIE_MAX_AGE_SEC = 180 * 86_400
KEY_IDLE_SEC = 2 * 3600
CHALLENGE_TTL_SEC = 600
SMS_TTL_SEC = 300
SMS_ATTEMPTS = 5
SLIDER_WIDTH = 260
SLIDER_PIECE = 44
SLIDER_PIECE_TOP = 53
SLIDER_MIN_TARGET = 70
SLIDER_TOLERANCE = 8
NONCE_MEMORY = 4096
CLIENT_SKEW_MS = 120_000
MAX_CHALLENGES = 4096

_NONCE = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_ID = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")

NOT_LOGGED_IN = {"code": -101, "message": "账号未登录", "error": "账号未登录，请重新登录"}
# A strict site's own browser whose session lapsed (or was never signed in):
# an ordinary sign-in prompt, not the terminal-facing "use a browser" refusal.
SESSION_TIMEOUT = {"code": -101, "message": "登录已超时", "error": "登录已超时，请重新登录"}
BROWSER_ONLY = {"code": -403, "message": "请使用浏览器登录", "error": "请使用浏览器登录"}
INTERCEPTED = {"code": -412, "message": "请求被拦截", "error": "请求被拦截"}
VERIFY = {
    "code": -352,
    "message": "请完成安全验证",
    "error": "操作过于频繁，请完成安全验证",
}


def switched_off() -> bool:
    return os.environ.get("LIFEWORLD_SITE_PROTECTION", "on").strip().lower() in {
        "off",
        "0",
        "false",
        "no",
        "disabled",
    }


def tier(state, app_id, handler=None) -> str:
    """Effective tier of one installed App website.

    Applies to static website clients reached through their own product host.
    Renderer clients and the development loopback /gui path stay ``none``.
    """
    if switched_off() or not app_id:
        return "none"
    if handler is not None and handler._host_app(state) != app_id:
        return "none"
    app = state.world.apps.get(app_id)
    package = getattr(app, "_package_manifest", None)
    if getattr(getattr(package, "client", None), "mode", "") != "static":
        return "none"
    value = getattr(package, "protection", "none")
    return value if value in TIERS else "none"


def idle_limit(current) -> int:
    """Idle timeout of one tier in World seconds."""
    return SESSION_IDLE_SEC.get(current, SESSION_IDLE_SEC["basic"])


def _sid(token):
    """Sessions are indexed by token digest; raw tokens are never stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ProtectionStore:
    """Per-Engine sessions (durable digests), page keys and challenges.

    Sessions are persisted to ``path`` when given (beside the World state) so an
    Engine restart keeps the browser signed in. Page keys, nonces, challenges
    and rate counters stay volatile: the page script refreshes its key on 412.

    Two clocks: ``world_clock`` (World seconds) measures session idle time and
    is what is persisted; ``clock`` (host monotonic) times the volatile
    machinery (page keys, slider/SMS lifetimes, rate windows). Both are
    injectable; ``world_clock`` defaults to ``clock`` for standalone use.
    """

    # Requests per session in one wall-clock window before the slider returns.
    rate_window_sec = 60.0
    rate_limit = 90

    def __init__(self, clock=time.monotonic, path=None, world_clock=None):
        self.clock = clock
        self.world_clock = world_clock if world_clock is not None else clock
        self.lock = Lock()
        self.path = Path(path) if path is not None else None
        self.sessions = {}
        self.keys = {}
        self.challenges = {}
        self.tickets = {}
        self._load()

    # ---- durability ----

    def _row(self, app_id, *, browser, active):
        now = self.world_clock()
        return {
            "app_id": app_id,
            "last": now,
            "saved_last": now,
            "calls": deque(),
            "challenge": False,
            "browser": browser,
            "active": active,
        }

    def _load(self):
        if self.path is None or not self.path.exists():
            return
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            schema = value.get("schema")
            rows = value["sessions"] if schema in (1, 2) else None
            if type(rows) is not list:
                raise ValueError("unsupported session file")
            fields = {"sid", "app_id", "browser", "active"}
            if schema == 2:
                fields = fields | {"last"}
            for row in rows:
                if (
                    type(row) is not dict
                    or set(row) != fields
                    or not _HEX64.fullmatch(str(row["sid"]))
                    or type(row["app_id"]) is not str
                    or type(row["browser"]) is not bool
                    or type(row["active"]) is not bool
                    or (schema == 2 and type(row["last"]) is not int)
                ):
                    raise ValueError("invalid session row")
                session = self._row(
                    row["app_id"], browser=row["browser"], active=row["active"]
                )
                # Schema 2 keeps last activity in World seconds, so idle time
                # continues across a restart; schema 1 files (no timestamp)
                # start idle from now.
                if schema == 2:
                    session["last"] = session["saved_last"] = row["last"]
                self.sessions[row["sid"]] = session
        except (OSError, ValueError, KeyError, AttributeError) as error:
            # A lost session file signs the browser out; it never grants access.
            import sys

            self.sessions.clear()
            print(
                "[site-protection] ignoring unreadable session file: "
                + type(error).__name__,
                file=sys.stderr,
                flush=True,
            )

    def _persist(self):
        """Write the session digests atomically. Caller holds the lock."""
        if self.path is None:
            return
        try:
            self._write_sessions()
        except OSError as error:
            # Persistence only protects against an Engine restart; a failed
            # write must not fail the sign-in that is happening now.
            import sys

            print(
                "[site-protection] session file not written: " + type(error).__name__,
                file=sys.stderr,
                flush=True,
            )

    def _write_sessions(self):
        rows = [
            {
                "sid": sid,
                "app_id": row["app_id"],
                "browser": row["browser"],
                "active": row["active"],
                "last": int(row["last"]),
            }
            for sid, row in self.sessions.items()
        ]
        for row in self.sessions.values():
            row["saved_last"] = row["last"]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name("." + self.path.name + ".tmp")
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"schema": 2, "sessions": rows}, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    # ---- sessions ----

    def create_session(self, app_id):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._prune()
            self.sessions[_sid(token)] = self._row(app_id, browser=False, active=True)
            self._persist()
        return token

    def issue_browser_session(self, app_id):
        """Mint this browser's device session for one site, initially dormant.

        Replaces any earlier device session of the same site. The raw token is
        returned once, for delivery into the browser profile only.
        """
        token = secrets.token_urlsafe(32)
        with self.lock:
            for sid in [
                sid
                for sid, row in self.sessions.items()
                if row["browser"] and row["app_id"] == app_id
            ]:
                self.sessions.pop(sid)
            self.sessions[_sid(token)] = self._row(app_id, browser=True, active=False)
            self._persist()
        return token

    def withdraw_browser_sessions(self):
        """Forget every device session (their cookies never reached the browser)."""
        with self.lock:
            stale = [sid for sid, row in self.sessions.items() if row["browser"]]
            for sid in stale:
                self.sessions.pop(sid)
            if stale:
                self._persist()
        return len(stale)

    def activate_browser_session(self, app_id):
        """Sign the browser's device session in; False if none was delivered."""
        with self.lock:
            for row in self.sessions.values():
                if row["browser"] and row["app_id"] == app_id:
                    row.update(active=True, last=self.world_clock(), challenge=False)
                    row["calls"].clear()
                    self._persist()
                    return True
        return False

    def login(self, app_id, token):
        """Complete a verified login from a request carrying ``token``.

        A browser that still holds its (dormant or expired) device session is
        signed in again on that same session and needs no new cookie (None).
        Any other client receives a fresh session token to set.
        """
        if token:
            with self.lock:
                row = self.sessions.get(_sid(token))
                if row is not None and row["browser"] and row["app_id"] == app_id:
                    row.update(active=True, last=self.world_clock(), challenge=False)
                    row["calls"].clear()
                    self._persist()
                    return None
        return self.create_session(app_id)

    def session(self, app_id, token, current="basic", *, touch=True):
        """The signed-in session for ``token``, or None.

        Expires the session after the tier's idle timeout in World seconds. A
        request counts as activity (``touch``) unless it is background work
        such as the page's change subscription.
        """
        if not token:
            return None
        sid = _sid(token)
        with self.lock:
            row = self.sessions.get(sid)
            if row is None or row["app_id"] != app_id or not row["active"]:
                return None
            now = self.world_clock()
            if now - row["last"] > idle_limit(current):
                # A device session expires into dormancy; login revives it.
                if row["browser"]:
                    row["active"] = False
                else:
                    self.sessions.pop(sid, None)
                self._persist()
                return None
            if touch and now > row["last"]:
                row["last"] = now
                if now - row["saved_last"] >= ACTIVITY_PERSIST_SEC:
                    self._persist()
            return row

    def signed_out_browser(self, app_id, token):
        """True when ``token`` is this browser's (dormant) device session."""
        if not token:
            return False
        with self.lock:
            row = self.sessions.get(_sid(token))
            return bool(
                row is not None
                and row["browser"]
                and row["app_id"] == app_id
                and not row["active"]
            )

    def note_call(self, token):
        """Count one signed request; True when the slider is now required."""
        with self.lock:
            row = self.sessions.get(_sid(token))
            if row is None:
                return True
            if row["challenge"]:
                return True
            now = self.clock()
            calls = row["calls"]
            calls.append(now)
            while calls and now - calls[0] > self.rate_window_sec:
                calls.popleft()
            if len(calls) > self.rate_limit:
                row["challenge"] = True
                calls.clear()
            return row["challenge"]

    def challenge_required(self, token):
        with self.lock:
            row = self.sessions.get(_sid(token))
            return bool(row and row["challenge"])

    # ---- page keys ----

    def issue_key(self, app_id, token):
        key_id = secrets.token_urlsafe(12)
        secret = secrets.token_urlsafe(24)
        with self.lock:
            self._prune()
            self.keys[key_id] = {
                "app_id": app_id,
                "session": _sid(token),
                "secret": secret,
                "last": self.clock(),
                "nonces": set(),
                "order": deque(),
                "max_t": 0,
            }
        return key_id + "." + secret

    def verify_signature(self, app_id, token, *, method, target, headers, body):
        key_id = headers.get("x-k", "")
        stamp = headers.get("x-t", "")
        nonce = headers.get("x-n", "")
        signature = headers.get("x-s", "").lower()
        if (
            not _ID.fullmatch(key_id or "")
            or not stamp.isdigit()
            or len(stamp) > 16
            or not _NONCE.fullmatch(nonce or "")
            or not _HEX64.fullmatch(signature or "")
        ):
            return False
        with self.lock:
            key = self.keys.get(key_id)
            now = self.clock()
            if (
                key is None
                or key["app_id"] != app_id
                or key["session"] != _sid(token)
                or now - key["last"] > KEY_IDLE_SEC
            ):
                return False
            message = "\n".join(
                (method, target, stamp, nonce, hashlib.sha256(body).hexdigest())
            ).encode("utf-8")
            expected = hmac.new(
                key["secret"].encode("ascii"), message, hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(expected, signature):
                return False
            moment = int(stamp)
            if nonce in key["nonces"] or moment < key["max_t"] - CLIENT_SKEW_MS:
                return False
            key["nonces"].add(nonce)
            key["order"].append(nonce)
            if len(key["order"]) > NONCE_MEMORY:
                key["nonces"].discard(key["order"].popleft())
            key["max_t"] = max(key["max_t"], moment)
            key["last"] = now
            return True

    # ---- slider and SMS ----

    def issue_challenge(self, app_id, *, purpose, token=""):
        challenge_id = secrets.token_urlsafe(12)
        secret = secrets.token_urlsafe(18)
        with self.lock:
            self._prune()
            self.challenges[challenge_id] = {
                "app_id": app_id,
                "purpose": purpose,
                "session": _sid(token) if token else "",
                "secret": secret,
                # The gap position exists only in the rendered puzzle image.
                "target": SLIDER_MIN_TARGET
                + secrets.randbelow(SLIDER_WIDTH - SLIDER_MIN_TARGET - 10),
                "seed": secrets.randbits(32),
                "expires": self.clock() + CHALLENGE_TTL_SEC,
            }
        return challenge_id + "." + secret

    def challenge_image(self, app_id, challenge_id):
        with self.lock:
            row = self.challenges.get(challenge_id)
            if row is None or row["app_id"] != app_id or self.clock() > row["expires"]:
                return None
            return row["target"], row["seed"]

    def solve_challenge(self, app_id, value, *, purpose, token=""):
        """Consume one slider challenge; True only for a drag onto the gap."""
        if type(value) is not dict:
            return False
        challenge_id, track, proof = value.get("id"), value.get("t"), value.get("p")
        if (
            type(challenge_id) is not str
            or type(track) is not str
            or type(proof) is not str
            or len(track) > 20000
        ):
            return False
        with self.lock:
            row = self.challenges.pop(challenge_id, None)
        if (
            row is None
            or row["app_id"] != app_id
            or row["purpose"] != purpose
            or row["session"] != (_sid(token) if token else "")
            or self.clock() > row["expires"]
        ):
            return False
        expected = hmac.new(
            row["secret"].encode("ascii"),
            (challenge_id + "|" + track).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, proof.lower()):
            return False
        return plausible_drag(track, row["target"])

    def clear_challenge(self, token):
        with self.lock:
            row = self.sessions.get(_sid(token))
            if row is not None:
                row["challenge"] = False
                row["calls"].clear()

    def issue_ticket(self, app_id, redirect):
        ticket = secrets.token_urlsafe(16)
        with self.lock:
            self._prune()
            self.tickets[ticket] = {
                "app_id": app_id,
                "redirect": redirect,
                "code": "",
                "expires": self.clock() + CHALLENGE_TTL_SEC,
                "attempts": 0,
            }
        return ticket

    def send_code(self, app_id, ticket):
        with self.lock:
            row = self.tickets.get(ticket)
            if row is None or row["app_id"] != app_id or self.clock() > row["expires"]:
                return None
            row["code"] = f"{secrets.randbelow(1_000_000):06d}"
            row["attempts"] = 0
            row["expires"] = self.clock() + SMS_TTL_SEC
            return row["code"]

    def sms_code(self, app_id, ticket):
        with self.lock:
            row = self.tickets.get(ticket)
            if row is None or row["app_id"] != app_id or self.clock() > row["expires"]:
                return None
            return row["code"] or None

    def check_code(self, app_id, ticket, code):
        """Return the ticket's redirect after a correct code, else None."""
        with self.lock:
            row = self.tickets.get(ticket)
            if row is None or row["app_id"] != app_id or self.clock() > row["expires"]:
                return None
            row["attempts"] += 1
            if row["attempts"] > SMS_ATTEMPTS:
                self.tickets.pop(ticket, None)
                return None
            if (
                not row["code"]
                or type(code) is not str
                or not hmac.compare_digest(row["code"], code.strip())
            ):
                return None
            self.tickets.pop(ticket, None)
            return row["redirect"]

    def _prune(self):
        now = self.clock()
        world_now = self.world_clock()
        for table, horizon in (
            (self.challenges, None),
            (self.tickets, None),
        ):
            if len(table) >= MAX_CHALLENGES:
                for key in [k for k, v in table.items() if v["expires"] < now]:
                    table.pop(key, None)
                while len(table) >= MAX_CHALLENGES:
                    table.pop(next(iter(table)))
        if len(self.sessions) >= MAX_CHALLENGES:
            for key in [
                k
                for k, v in self.sessions.items()
                if not v["browser"]
                and world_now - v["last"] > max(SESSION_IDLE_SEC.values())
            ]:
                self.sessions.pop(key, None)
        if len(self.keys) >= MAX_CHALLENGES * 4:
            for key in [
                k for k, v in self.keys.items() if now - v["last"] > KEY_IDLE_SEC
            ]:
                self.keys.pop(key, None)


def plausible_drag(track_json, target):
    """A pointer drag from the slider start that ends on the puzzle gap.

    Desktop automation may deliver only down / one move / up (CUA drags jump),
    so there is no minimum point count beyond that and no timing floor.
    """
    try:
        track = json.loads(track_json)
    except ValueError:
        return False
    if (
        type(track) is not list
        or not 3 <= len(track) <= 600
        or any(
            type(point) is not list
            or len(point) != 2
            or any(type(v) is not int for v in point)
            for point in track
        )
    ):
        return False
    xs = [point[0] for point in track]
    ts = [point[1] for point in track]
    if xs[0] > SLIDER_TOLERANCE or ts[0] != 0:
        return False
    if any(b < a for a, b in zip(ts, ts[1:])):
        return False
    if any(x < 0 or x > SLIDER_WIDTH for x in xs):
        return False
    return abs(xs[-1] - target) <= SLIDER_TOLERANCE


def captcha_png(target, seed):
    """Puzzle background with a visible gap at ``target`` (CSS pixels)."""
    import random

    from PIL import Image, ImageDraw

    rng = random.Random(seed)
    width, height = SLIDER_WIDTH + SLIDER_PIECE, 150
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    top, bottom = [rng.randrange(60, 200) for _ in range(3)], [
        rng.randrange(60, 200) for _ in range(3)
    ]
    for y in range(height):
        mix = y / (height - 1)
        draw.line(
            [(0, y), (width, y)],
            fill=tuple(int(a + (b - a) * mix) for a, b in zip(top, bottom)),
        )
    for _ in range(14):
        x, y, r = rng.randrange(width), rng.randrange(height), rng.randrange(8, 34)
        draw.ellipse(
            (x - r, y - r, x + r, y + r),
            fill=tuple(rng.randrange(40, 230) for _ in range(3)),
        )
    y = SLIDER_PIECE_TOP
    draw.rectangle(
        (target, y, target + SLIDER_PIECE - 1, y + SLIDER_PIECE - 1),
        fill=(40, 40, 40),
        outline=(255, 255, 255),
        width=2,
    )
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


SESSION_FILE = "site-sessions.json"
_STORE_LOCK = Lock()


def world_seconds(state) -> int:
    """Current World time in seconds since the epoch (the simulated clock).

    ``state.world.clock`` is the Engine's authoritative WorldClock (wall mode
    or the native time owner's settled cut); read it on each call so a World
    rebuilt in place is followed.
    """
    return int(state.world.clock.seconds())


def store(state) -> ProtectionStore:
    value = getattr(state, "site_protection", None)
    if value is None:
        with _STORE_LOCK:
            value = getattr(state, "site_protection", None)
            if value is None:
                state_path = getattr(state, "state_path", None)
                value = ProtectionStore(
                    path=Path(state_path).parent / SESSION_FILE
                    if state_path is not None
                    else None,
                    world_clock=lambda: world_seconds(state),
                )
                state.site_protection = value
    return value


# ---- browser device sessions (I-19) ----


def _app_host(state, app_id):
    domains = getattr(state, "app_domains", None)
    if domains and app_id in domains:
        return domains[app_id]
    return next(
        host for host, owner in state.domain_apps.items() if owner == app_id
    )


def browser_apps(state):
    """Protected App websites on the persona's desktop, in installation order."""
    from lifeworld.gui.client_sessions import website_selected

    return [
        app_id
        for app_id in state.world.apps
        if "gui" in state.app_interfaces.get(app_id, ())
        and tier(state, app_id) != "none"
        and website_selected(state, app_id)
    ]


def signed_in_at_start(state, app_id) -> bool:
    """Task policy: protected sites start signed in unless installed with
    ``"signed_in": false``."""
    try:
        installation = state.environment_package.app(app_id)
    except KeyError:
        return True
    return getattr(installation, "signed_in", True) is not False


def grant_browser_session(state, app_id):
    """Sign the persona's browser in to one App website (the single API).

    Used by trial-start seeding and by user-delegated login, when the user
    completes the sign-in, slider or SMS step on the Agent's behalf. It
    (re)activates the device session whose cookie the controller delivered
    into the browser profile at trial start, and clears any pending slider
    on it. A running browser is signed in from its next page load or request;
    nothing is written to the guest and no browser restart is needed.

    Returns a receipt without secrets:
    ``{"app_id", "granted": bool, "reason"}`` where ``reason`` is
    ``"signed_in"``; ``"not_protected"`` (tier ``none``, including the
    ``LIFEWORLD_SITE_PROTECTION=off`` switch: there is no login to complete);
    or ``"browser_not_provisioned"`` (no device cookie was delivered, e.g. a
    controller without I-19 support; the user must log in in the browser).
    """
    if (
        app_id not in state.world.apps
        or tier(state, app_id) == "none"
        or "gui" not in state.app_interfaces.get(app_id, ())
    ):
        return {"app_id": app_id, "granted": False, "reason": "not_protected"}
    if not store(state).activate_browser_session(app_id):
        return {"app_id": app_id, "granted": False, "reason": "browser_not_provisioned"}
    return {"app_id": app_id, "granted": True, "reason": "signed_in"}


def seed_browser_sessions(state):
    """Controller-only (privileged ``POST /browser-sessions``) trial-start seeding.

    Mints one device session per protected website and signs in those the Task
    does not opt out of. Returns the cookies to write into the closed browser
    profile; the response is consumed by the controller and never logged.
    Calling it again replaces every device session (the previous cookies stop
    working), so it belongs before the Agent starts.
    """
    protection = store(state)
    rows = []
    for app_id in browser_apps(state):
        token = protection.issue_browser_session(app_id)
        signed_in = signed_in_at_start(state, app_id)
        if signed_in and not grant_browser_session(state, app_id)["granted"]:
            raise RuntimeError("browser session could not be granted: " + app_id)
        rows.append(
            {
                "app_id": app_id,
                "host": _app_host(state, app_id),
                "name": COOKIE,
                "value": token,
                "signed_in": signed_in,
            }
        )
    return {"sessions": rows}


def withdraw_browser_sessions(state):
    """Controller-only (privileged ``POST /browser-sessions/withdraw``).

    Called when the controller could not write the seeded cookies into the
    browser profile: the browser then holds no device cookie, so the sites ask
    for a login (as before I-19) and a delegated sign-in honestly reports
    ``browser_not_provisioned`` instead of activating a session no browser has.
    """
    return {"withdrawn": store(state).withdraw_browser_sessions()}


def _cookie(handler):
    raw = handler.headers.get("Cookie", "") or ""
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value.strip()
    return ""


def _session_cookie(token):
    return (
        f"{COOKIE}={token}; Path=/; Max-Age={COOKIE_MAX_AGE_SEC}; "
        "Secure; HttpOnly; SameSite=Lax"
    )


def _login_cookie(protection, app_id, handler):
    token = protection.login(app_id, _cookie(handler))
    return [] if token is None else [("Set-Cookie", _session_cookie(token))]


def _send(handler, status, body, kind, headers=()):
    handler.send_response(status)
    handler.send_header("Content-Type", kind)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler._write_body(body)


def _json(handler, status, value, headers=(), *, lang="zh-CN"):
    _send(
        handler,
        status,
        json.dumps(public_message(value, lang), ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        "application/json; charset=utf-8",
        headers,
    )


def _safe_redirect(value):
    if (
        type(value) is not str
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or value.startswith(ROUTE_PREFIX)
        or any(ord(c) < 33 for c in value)
        or len(value) > 2048
    ):
        return "/"
    return value


def _login_location(handler):
    target = _safe_redirect(handler.path)
    return ROUTE_PREFIX + "login?redirect=" + quote(target, safe="")


def _read_json(handler, limit=32768):
    if (
        handler.headers.get("Content-Type", "").split(";", 1)[0].strip()
        != "application/json"
    ):
        return None
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= limit:
            return None
        return json.loads(handler.rfile.read(length))
    except (ValueError, UnicodeError):
        return None


# ---- hooks used by the product HTTP surface ----


def document_gate(handler, state, app_id):
    """Gate a product HTML document. True when a response was already sent."""
    current = tier(state, app_id, handler)
    if current == "none":
        return False
    protection = store(state)
    token = _cookie(handler)
    if protection.session(app_id, token, current) is None:
        handler.send_response(302)
        handler.send_header("Location", _login_location(handler))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    if current in SIGNED_TIERS and protection.challenge_required(token):
        _send(
            handler,
            200,
            _verify_page(state, app_id, protection, token),
            "text/html; charset=utf-8",
        )
        return True
    return False


def decorate_document(state, app_id, handler, raw):
    """Add the site's security script (and page key) to an allowed document."""
    current = tier(state, app_id, handler)
    if current == "none":
        return raw
    head = '<script src="' + SDK_PATH + '"></script>'
    if current in SIGNED_TIERS:
        key = store(state).issue_key(app_id, _cookie(handler))
        head = '<meta name="request-token" content="' + key + '">' + head
    text = raw.decode("utf-8")
    match = re.search(r"<head\b[^>]*>", text, flags=re.IGNORECASE)
    if match:
        text = text[: match.end()] + head + text[match.end() :]
    else:
        text = head + text
    return text.encode("utf-8")


def data_gate(handler, state, app_id):
    """Gate page data such as config.json. True when a response was sent."""
    current = tier(state, app_id, handler)
    if current == "none":
        return False
    protection = store(state)
    token = _cookie(handler)
    if protection.session(app_id, token, current) is None:
        _deny(handler, state, current, protection, app_id, token)
        return True
    return False


def _deny(handler, state, current, protection, app_id, token):
    """Answer a request without a signed-in session.

    ``strict`` refuses clients without this browser's device cookie with 403
    "请使用浏览器登录"; the browser itself, whose session lapsed or was never
    signed in, gets the ordinary 401 sign-in prompt (the page script then
    opens the login page). Other tiers always answer 401.
    """
    if current == "strict" and not protection.signed_out_browser(app_id, token):
        _json(handler, 403, BROWSER_ONLY, lang=language(state))
    else:
        _json(
            handler,
            401,
            SESSION_TIMEOUT if current == "strict" else NOT_LOGGED_IN,
            lang=language(state),
        )


def api_gate(handler, state, app_id, endpoint, *, post):
    """Gate one ``/app-api`` request. True when a response was already sent."""
    current = tier(state, app_id, handler)
    if current == "none":
        return False
    protection = store(state)
    token = _cookie(handler)
    # The page's background change subscription is not user activity.
    if protection.session(app_id, token, current, touch=endpoint != "changes") is None:
        _deny(handler, state, current, protection, app_id, token)
        return True
    if current not in SIGNED_TIERS or endpoint == "changes":
        return False
    if protection.challenge_required(token):
        _json(handler, 429, VERIFY, lang=language(state))
        return True
    body = b""
    if post:
        try:
            length = int(handler.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > 16 * 1024 * 1024 + 65536:
            _json(handler, 412, INTERCEPTED, lang=language(state))
            return True
        body = handler.rfile.read(length) if length else b""
        # Hand the exact bytes on to the ordinary JSON endpoint.
        handler.rfile = io.BytesIO(body)
    headers = {
        name: handler.headers.get(name, "") or "" for name in ("x-k", "x-t", "x-n", "x-s")
    }
    if not protection.verify_signature(
        app_id,
        token,
        method=handler.command,
        target=handler.path,
        headers=headers,
        body=body,
    ):
        _json(handler, 412, INTERCEPTED, lang=language(state))
        return True
    if protection.note_call(token):
        _json(handler, 429, VERIFY, lang=language(state))
        return True
    return False


def serve_route(handler, state, path, *, post=False):
    """Serve the site's own ``/passport/`` pages. False leaves routing as is."""
    if not path.startswith(ROUTE_PREFIX):
        return False
    app_id = handler._host_app(state)
    if (
        app_id is None
        or tier(state, app_id, handler) == "none"
        or not handler._interface_allows_app(state, app_id, "gui")
    ):
        return False
    current = tier(state, app_id, handler)
    protection = store(state)
    name = path[len(ROUTE_PREFIX) :]
    query = parse_qs(urlparse(handler.path).query)
    if not post and name == "sdk.js":
        _send(handler, 200, _sdk_source(language(state)), "text/javascript; charset=utf-8")
    elif not post and name == "captcha":
        found = protection.challenge_image(app_id, query.get("id", [""])[0])
        if found is None:
            handler._404()
        else:
            _send(handler, 200, captcha_png(*found), "image/png")
    elif not post and name == "login":
        redirect = _safe_redirect(query.get("redirect", ["/"])[0])
        if protection.session(app_id, _cookie(handler), current) is not None:
            handler.send_response(302)
            handler.send_header("Location", redirect)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            _send(
                handler,
                200,
                _login_page(state, app_id, current, protection, redirect),
                "text/html; charset=utf-8",
            )
    elif post and name == "login":
        body = _read_json(handler)
        redirect = _safe_redirect((body or {}).get("redirect", "/"))
        if not protection.solve_challenge(app_id, body, purpose="login"):
            _json(handler, 400, {"code": -105, "message": "验证失败，请重试", "error": "验证失败，请重试"}, lang=language(state))
        elif current == "strict":
            _json(
                handler,
                200,
                {"code": 0, "next": "sms", "ticket": protection.issue_ticket(app_id, redirect)},
            )
        else:
            _json(
                handler,
                200,
                {"code": 0, "redirect": redirect},
                _login_cookie(protection, app_id, handler),
            )
    elif post and name == "sms/send" and current == "strict":
        body = _read_json(handler) or {}
        ticket = body.get("ticket")
        if type(ticket) is not str or protection.send_code(app_id, ticket) is None:
            _json(handler, 400, {"code": -106, "message": "验证已过期，请刷新页面", "error": "验证已过期，请刷新页面"}, lang=language(state))
        else:
            _json(
                handler,
                200,
                {"code": 0, "notice": ROUTE_PREFIX + "sms/notice?ticket=" + quote(ticket)},
            )
    elif not post and name == "sms/notice" and current == "strict":
        code = protection.sms_code(app_id, query.get("ticket", [""])[0])
        if code is None:
            handler._404()
        else:
            _send(handler, 200, _sms_notice_png(state, app_id, code), "image/png")
    elif post and name == "sms/verify" and current == "strict":
        body = _read_json(handler) or {}
        redirect = protection.check_code(app_id, body.get("ticket"), body.get("code"))
        if redirect is None:
            _json(handler, 400, {"code": -107, "message": "验证码错误或已过期", "error": "验证码错误或已过期"}, lang=language(state))
        else:
            _json(
                handler,
                200,
                {"code": 0, "redirect": redirect},
                _login_cookie(protection, app_id, handler),
            )
    elif not post and name == "token" and current in SIGNED_TIERS:
        token = _cookie(handler)
        if protection.session(app_id, token, current) is None:
            _deny(handler, state, current, protection, app_id, token)
        else:
            _json(handler, 200, {"code": 0, "token": protection.issue_key(app_id, token)})
    elif not post and name == "verify" and current in SIGNED_TIERS:
        token = _cookie(handler)
        if protection.session(app_id, token, current) is None:
            _deny(handler, state, current, protection, app_id, token)
        else:
            _json(
                handler,
                200,
                {
                    "code": 0,
                    "challenge": protection.issue_challenge(
                        app_id, purpose="risk", token=token
                    ),
                },
            )
    elif post and name == "verify" and current in SIGNED_TIERS:
        token = _cookie(handler)
        body = _read_json(handler)
        if protection.session(app_id, token, current) is None:
            _deny(handler, state, current, protection, app_id, token)
        elif not protection.solve_challenge(app_id, body, purpose="risk", token=token):
            _json(handler, 400, {"code": -105, "message": "验证失败，请重试", "error": "验证失败，请重试"}, lang=language(state))
        else:
            protection.clear_challenge(token)
            _json(handler, 200, {"code": 0})
    else:
        handler._404()
    return True


# ---- pages ----


def _brand(state, app_id):
    app = state.world.apps[app_id]
    package = getattr(app, "_package_manifest", None)
    return str(getattr(package, "display_name", "") or getattr(app, "name", "") or "")


def _masked_user(state):
    ctx = getattr(getattr(state, "world", None), "ctx", None)
    name = str(getattr(ctx, "current_user_name", "") or "")
    if not name:
        return ""
    return name[0] + "*" * max(1, len(name) - 1)


_PAGE_STYLE = (
    "body{margin:0;font:15px/1.6 -apple-system,'PingFang SC','Microsoft YaHei',"
    "'WenQuanYi Zen Hei',sans-serif;background:#f3f5f8;color:#1f2329}"
    "main{max-width:420px;margin:72px auto;padding:32px 36px;background:#fff;"
    "border-radius:10px;box-shadow:0 6px 24px rgba(0,0,0,.08)}"
    "h1{font-size:22px;margin:0 0 6px}p.sub{color:#646a73;margin:0 0 24px}"
    "footer{max-width:420px;margin:-56px auto 0;text-align:center;color:#8f959e;"
    "font-size:12px}"
)


def _page(title, body, meta="", *, lang="zh-CN"):
    return (
        '<!doctype html><html lang="' + lang + '"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        + meta
        + "<title>"
        + html.escape(title)
        + "</title><style>"
        + _PAGE_STYLE
        + '</style><script src="'
        + SDK_PATH
        + '"></script></head><body>'
        + body
        + "<noscript>"
        + ("Please enable JavaScript to use this site." if lang == "en" else "请开启 JavaScript 后使用本站。")
        + "</noscript></body></html>"
    ).encode("utf-8")


def _login_page(state, app_id, current, protection, redirect):
    brand = _brand(state, app_id)
    user = _masked_user(state)
    challenge = protection.issue_challenge(app_id, purpose="login")
    lang = language(state)
    greeting = (
        "欢迎回来，" + html.escape(user) if user else "欢迎登录"
    )
    note = (
        "为保障账户与资金安全，网上银行仅支持在浏览器中登录，登录需短信验证；"
        + str(idle_limit("strict") // 60)
        + "分钟无操作将自动退出。"
        if current == "strict"
        else "登录后即可继续使用，本机将保持登录状态。"
    )
    if lang == "en":
        greeting = "Welcome back, " + html.escape(user) if user else "Welcome back"
        note = (
            "For account security, online banking requires browser sign-in and an SMS code. "
            + str(idle_limit("strict") // 60)
            + " minutes of inactivity will sign you out."
            if current == "strict"
            else "Sign in to continue. This device will stay signed in."
        )
    body = (
        '<main><h1>' + html.escape(brand) + '</h1><p class="sub">' + greeting
        + '</p><div id="passport-login" data-redirect="' + html.escape(redirect)
        + '" data-mode="' + ("sms" if current == "strict" else "slider")
        + '"></div><p class="sub" style="margin:20px 0 0;font-size:13px">'
        + note + "</p></main><footer>© " + html.escape(brand)
        + (" · Account security" if lang == "en" else " · 账号安全中心") + "</footer>"
    )
    meta = '<meta name="login-challenge" content="' + challenge + '">'
    return _page(("Sign in - " if lang == "en" else "登录 - ") + brand, body, meta, lang=lang)


def _verify_page(state, app_id, protection, token):
    brand = _brand(state, app_id)
    lang = language(state)
    challenge = protection.issue_challenge(app_id, purpose="risk", token=token)
    body = (
        "<main><h1>安全验证</h1><p class=\"sub\">检测到您的访问存在异常，请完成验证后继续访问"
        + html.escape(brand)
        + '。</p><div id="passport-verify"></div></main>'
    )
    if lang == "en":
        body = (
            '<main><h1>Security check</h1><p class="sub">Unusual activity detected. '
            'Please complete verification to continue to ' + html.escape(brand)
            + '.</p><div id="passport-verify"></div></main>'
        )
    meta = '<meta name="verify-challenge" content="' + challenge + '">'
    return _page(("Security check - " if lang == "en" else "安全验证 - ") + brand, body, meta, lang=lang)


def _sms_notice_png(state, app_id, code):
    from PIL import Image, ImageDraw

    from lifeworld.gui.synth import _try_font

    brand = _brand(state, app_id)
    image = Image.new("RGB", (360, 112), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 359, 111), radius=14, fill=(248, 248, 250), outline=(220, 222, 226))
    small, text = _try_font(12), _try_font(15)
    english = language(state) == "en"
    draw.text((16, 12), "Messages · " + brand if english else "信息  ·  现在", fill=(120, 124, 130), font=small)
    lines = [
        "【" + brand + "】验证码 " + code + "，",
        "用于网上银行登录，5分钟内有效。",
        "请勿将验证码告知他人。",
    ]
    if english:
        lines = [
            "Verification code: " + code,
            "Bank sign-in. Valid for 5 minutes.",
            "Do not share this code.",
        ]
    for index, line in enumerate(lines):
        draw.text((16, 34 + index * 22), line, fill=(31, 35, 41), font=text)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


_SDK = None
_SDK_EN = None


def _sdk_source(lang="zh-CN"):
    global _SDK, _SDK_EN
    if _SDK is None:
        raw = (Path(__file__).with_name("site_protection.js")).read_text(encoding="utf-8")
        _SDK = raw.encode("utf-8")
        _SDK_EN = re.sub(
            r"/\*__ZH_TEXT_START__\*/.*?/\*__ZH_TEXT_END__\*/",
            "{}",
            raw,
            flags=re.DOTALL,
        ).encode("utf-8")
    return _SDK_EN if lang == "en" else _SDK
