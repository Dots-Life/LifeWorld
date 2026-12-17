"""Tests for per-actor client_state isolation and sensitive draft redaction."""

from __future__ import annotations

import json
from types import SimpleNamespace

from worldengine_sdk._base_app import BaseApp


class _DummyClock:
    def iso(self) -> str:
        return "2026-12-01T10:00:00+08:00"


class _DummyApp(BaseApp):
    app_id = "dummy"
    name = "Dummy"


def _make_app() -> _DummyApp:
    return _DummyApp(SimpleNamespace(clock=_DummyClock()))


def test_save_draft_redacts_passwords_cards_and_otp_and_never_persists_secrets():
    app = _make_app()
    app.set_user("alice")

    # 1. Rejected login with nested fields.password should not store any draft
    app.save_draft("login", {"fields": {"email": "a@example.com", "password": "SuperSecretPassword123!"}})
    # 2. Rejected checkout with card_number, cvv, expiry should not store secrets
    app.save_draft(
        "submit_payment",
        {"card_number": "4111111111111111", "cvv": "999", "expiry": "12/29", "order_note": "leave at door"},
    )
    # 3. Rejected OTP verification
    app.save_draft("verify_code", {"code": "654321"})
    # 4. Non-sensitive form failure still keeps draft for the same actor
    app.save_draft("update_profile", {"display_name": "Alice", "city": "Shanghai"})

    snap_text = json.dumps(app._snapshot_runtime(), ensure_ascii=False)
    for secret in ("SuperSecretPassword123!", "4111111111111111", "999", "12/29", "654321"):
        assert secret not in snap_text

    drafts = app.client_state["drafts"]
    assert len(drafts) == 1
    assert drafts[0]["action"] == "update_profile"
    assert drafts[0]["payload"] == {"display_name": "Alice", "city": "Shanghai"}
    assert "_actor_id" not in drafts[0]


def test_client_state_isolated_across_actors_and_survives_snapshot_restore():
    app = _make_app()
    app.set_user("alice")
    app.record_activity("create_note", ok=True, source="gui")
    app.record_search("search_notes", {"q": "alice private medical"})
    app.save_draft("create_note", {"title": "Alice Draft"})

    app.set_user("bob")
    assert app.client_state["recent_activity"] == []
    assert app.client_state["recent_searches"] == []
    assert app.client_state["drafts"] == []

    app.record_activity("browse", ok=True, source="gui")
    app.record_search("search_notes", {"q": "bob query"})
    assert len(app.client_state["recent_activity"]) == 1
    assert app.client_state["recent_searches"][0]["query"] == {"q": "bob query"}

    # Snapshot and restore into a brand new app instance
    snap = app._snapshot_runtime()
    restored = _make_app()
    restored._restore_runtime(snap)

    # Bob only sees Bob's entries
    restored.set_user("bob")
    assert [x["action"] for x in restored.client_state["recent_activity"]] == ["browse"]
    assert [x["query"]["q"] for x in restored.client_state["recent_searches"]] == ["bob query"]
    assert restored.client_state["drafts"] == []

    # Alice still sees Alice's entries after restore
    restored.set_user("alice")
    assert [x["action"] for x in restored.client_state["recent_activity"]] == ["create_note"]
    assert [x["query"]["q"] for x in restored.client_state["recent_searches"]] == ["alice private medical"]
    assert [x["payload"]["title"] for x in restored.client_state["drafts"]] == ["Alice Draft"]
