"""Controller-issued product sessions for installed desktop clients.

Sessions authorize one installed App and persona, never an Engine operation.
They are volatile, revoked on replacement or Engine restart, and not derived
from anything an untrusted client claims about its identity.
"""

import base64
import hmac
import secrets

from lifeworld.apps.client_delivery import artifact_digest


class ClientSessions:
    def __init__(self):
        self._sessions = {}

    def issue(self, app_id, variant, persona_id):
        token = secrets.token_urlsafe(32)
        self._sessions[app_id] = (token, variant, persona_id)
        return token

    def revoke(self, app_id):
        self._sessions.pop(app_id, None)

    def allows(self, app_id, variant, persona_id, token):
        expected = self._sessions.get(app_id)
        return bool(
            type(token) is str
            and token.isascii()
            and expected
            and expected[1:] == (variant, persona_id)
            and hmac.compare_digest(expected[0], token)
        )


def installation_payload(state, body):
    if type(body) is not dict or set(body) != {"app_id", "gui_client"}:
        raise ValueError("client installation requires app_id and exact gui_client")
    installation = state.environment_package.app(body["app_id"])
    selected = installation.gui_client
    if (
        "gui" not in installation.interfaces
        or selected.get("kind") not in {"native", "web_desktop"}
        or body["gui_client"] != selected
    ):
        raise ValueError("client installation is not selected by this environment")
    raw = (
        state.environment_package.root / "client-artifacts" / body["app_id"] / "client.zip"
    ).read_bytes()
    if artifact_digest(raw) != selected["artifact_digest"]:
        raise ValueError("client installation digest changed after composition")
    token = state.client_sessions.issue(
        body["app_id"], selected["variant"], state.persona_id
    )
    return {
        "gui_client": selected,
        "artifact": base64.b64encode(raw).decode("ascii"),
        "session": {
            "base_url": "http://" + installation.package.domain,
            "token": token,
        },
    }


def website_selected(state, app_id):
    return state.environment_package.app(app_id).gui_client.get("kind") == "website"


def serve_desktop_api(handler, state, path, *, post=False):
    if not path.startswith("/app-client/"):
        return False
    app_id = handler._host_app(state)
    if app_id is None or "gui" not in state.app_interfaces.get(app_id, ()):
        handler._404()
        return True
    selected = state.environment_package.app(app_id).gui_client
    authorization = handler.headers.get("Authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if selected.get("kind") not in {
        "native",
        "web_desktop",
    } or not state.client_sessions.allows(
        app_id, selected["variant"], state.persona_id, token
    ):
        handler._json({"error": "Please sign in again", "code": "session_denied"}, 401)
        return True
    # Desktop APIs do not accept ambient browser credentials or cross-origin
    # requests. Website JSON keeps its separate Origin checks unchanged.
    if handler.headers.get("Origin") or handler.headers.get("Sec-Fetch-Site"):
        handler._json({"error": "Request refused", "code": "origin_denied"}, 403)
        return True
    from lifeworld.gui.static_client import serve_client_api

    return serve_client_api(
        handler,
        state,
        "/gui/" + app_id + "/_api/" + path.removeprefix("/app-client/"),
        post=post,
        desktop_authorized=True,
    )
