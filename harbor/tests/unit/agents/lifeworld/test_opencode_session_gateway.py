"""The guest can resume its conversation without obtaining server privileges."""

import http.client
import json
import queue
from types import SimpleNamespace

import pytest

from harbor_cua import opencode_session_gateway as module
from harbor_cua.opencode_session_gateway import MAX_BODY, Rejected, SessionGateway


@pytest.fixture
def gateway():
    calls = []

    def request(method, path, body=None):
        calls.append((method, path, body))
        if method == "GET" and path == "/config":
            return {"share": "disabled", "provider": {"apiKey": "private-model-key"}}
        if method == "GET" and path == "/session/ses_owned":
            return {
                "id": "ses_owned",
                "directory": "/home/user/Documents",
                "title": "Assistant",
                "private_metadata": "not-public",
            }
        if method == "POST":
            return {"parts": [{"type": "text", "text": "Native response"}]}
        raise AssertionError((method, path, body))

    instance = SessionGateway(request, "/home/user/Documents", ("127.0.0.1", 0))
    instance.register("ses_owned")
    instance.start()
    calls.clear()
    try:
        yield SimpleNamespace(instance=instance, calls=calls)
    finally:
        instance.close()


def call(gateway, method, path, body=None, headers=None):
    connection = http.client.HTTPConnection(
        "127.0.0.1", gateway.server.server_port, timeout=2
    )
    raw = json.dumps(body) if body is not None else None
    try:
        connection.request(
            method,
            path,
            body=raw,
            headers=headers or {"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_native_cli_flow_preserves_text_and_exposes_no_configuration(gateway):
    instance = gateway.instance
    status, metadata = call(instance, "GET", "/session/ses_owned")
    assert status == 200
    assert metadata == {
        "id": "ses_owned",
        "title": "Assistant",
        "directory": "/home/user/Documents",
    }
    assert call(instance, "GET", "/config") == (200, {"share": "disabled"})
    assert call(instance, "GET", "/path") == (
        200,
        {"directory": "/home/user/Documents"},
    )
    prompt = {"parts": [{"type": "text", "text": "  13:15 已到。\n继续处理。  "}]}
    assert (
        call(
            instance,
            "POST",
            "/session/ses_owned/message?directory=%2Fhome%2Fuser%2FDocuments",
            prompt,
        )[0]
        == 200
    )
    assert gateway.calls == [
        ("GET", "/session/ses_owned", None),
        ("POST", "/session/ses_owned/message", prompt),
    ]


def test_absent_query_works_with_guest_python_strict_parser(gateway, monkeypatch):
    original = module.urllib.parse.parse_qsl
    parsed_queries = []

    def guest_parser(query, **options):
        # Python 3.10 raises here; the controller's Python 3.13 accepts it.
        # Model the actual guest behavior so this cannot regress on newer CI.
        if query == "":
            raise ValueError("bad query field: ''")
        assert options == {
            "keep_blank_values": True,
            "strict_parsing": True,
            "errors": "strict",
        }
        parsed_queries.append(query)
        return original(query, **options)

    monkeypatch.setattr(module.urllib.parse, "parse_qsl", guest_parser)
    prompt = {"parts": [{"type": "text", "text": "Continue the same conversation."}]}
    assert call(gateway.instance, "GET", "/session/ses_owned")[0] == 200
    assert (
        call(gateway.instance, "POST", "/session/ses_owned/message", prompt)[0] == 200
    )
    assert not parsed_queries
    assert (
        call(gateway.instance, "GET", "/config?directory=%2Fhome%2Fuser%2FDocuments")[0]
        == 200
    )
    assert call(gateway.instance, "GET", "/config?directory=")[0] == 403
    assert call(gateway.instance, "GET", "/config?workspace=")[0] == 403
    assert parsed_queries == [
        "directory=%2Fhome%2Fuser%2FDocuments",
        "directory=",
        "workspace=",
    ]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/session/ses_other"),
        ("POST", "/session/ses_other/message"),
        ("GET", "/provider"),
        ("GET", "/config/providers"),
        ("PATCH", "/config"),
        ("POST", "/pty"),
        ("PUT", "/auth/gateway"),
        ("POST", "/session/ses_owned/shell"),
        ("POST", "/session/ses_owned/command"),
        ("POST", "/session/ses_owned/fork"),
        ("POST", "/session"),
        ("GET", "/session"),
        ("GET", "/file/content?path=/proc/505/environ"),
        ("GET", "/session/ses_owned?directory=/tmp"),
        ("GET", "/session/ses_owned?workspace=other"),
        ("GET", "/session/ses_owned?directory=%ZZ"),
        ("GET", "/session/ses_owned?directory=%FF"),
        ("GET", "/session/ses_owned?directory=/home/user/Documents&directory=/tmp"),
        ("GET", "/session/ses_owned/../ses_other"),
        ("GET", "/session%2Fses_owned"),
        ("GET", "/session/ses_owned#hidden"),
        ("GET", "http://127.0.0.1:18432/config"),
    ],
)
def test_administrative_and_ambiguous_targets_never_reach_backend(
    gateway, method, path
):
    assert call(gateway.instance, method, path, {})[0] == 403
    assert not gateway.calls


@pytest.mark.parametrize(
    "body",
    [
        {"parts": [{"type": "text", "text": "continue"}], "model": {}},
        {"parts": [{"type": "text", "text": "continue"}], "agent": "unsafe"},
        {"parts": [{"type": "text", "text": "continue"}], "system": "override"},
        {"parts": [{"type": "text", "text": "continue"}], "tools": {"all": True}},
        {"parts": [{"type": "text", "text": "continue", "synthetic": True}]},
        {"parts": [{"type": "file", "url": "file:///proc/505/environ"}]},
        {"parts": [{"type": "text", "text": " "}]},
        {"parts": []},
        {"parts": [{"type": "text", "text": "x"}] * 33},
        [],
        None,
    ],
)
def test_only_plain_text_prompts_can_be_forwarded(gateway, body):
    with pytest.raises(Rejected):
        gateway.instance.dispatch("POST", "/session/ses_owned/message", body)
    assert not gateway.calls


def test_http_body_limits_and_backend_error_do_not_expose_secrets(gateway):
    assert (
        call(
            gateway.instance,
            "POST",
            "/session/ses_owned/message",
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_BODY + 1),
            },
        )[0]
        == 413
    )
    assert not gateway.calls

    def failure(*_):
        raise RuntimeError("provider apiKey=private-model-key")

    gateway.instance.request = failure
    status, response = call(gateway.instance, "GET", "/session/ses_owned")
    assert status == 502
    assert "private-model-key" not in json.dumps(response)


def test_sse_filters_other_sessions_and_tracks_only_native_permission_rejection(
    gateway,
):
    instance = gateway.instance
    connection = http.client.HTTPConnection(
        "127.0.0.1", instance.server.server_port, timeout=2
    )
    connection.request("GET", "/event")
    stream = connection.getresponse()
    assert stream.status == 200
    unrelated = {
        "type": "message.updated",
        "properties": {"info": {"sessionID": "ses_other", "secret": "private"}},
    }
    permission = {
        "type": "permission.asked",
        "properties": {
            "id": "per_owned",
            "sessionID": "ses_owned",
            "permission": "bash",
        },
    }
    try:
        instance.publish(unrelated)
        instance.publish(
            {"type": "provider.updated", "properties": {"apiKey": "secret"}}
        )
        instance.publish(
            {"type": "server.heartbeat", "properties": {"secret": "private"}}
        )
        instance.publish(permission)
        assert json.loads(stream.readline()[5:]) == {
            "type": "server.heartbeat",
            "properties": {},
        }
        assert stream.readline() == b"\n"
        assert json.loads(stream.readline()[5:]) == permission
        assert (
            call(instance, "POST", "/permission/per_owned/reply", {"reply": "once"})[0]
            == 403
        )
        assert (
            call(instance, "POST", "/permission/per_other/reply", {"reply": "reject"})[
                0
            ]
            == 403
        )
        assert (
            call(instance, "POST", "/permission/per_owned/reply", {"reply": "reject"})[
                0
            ]
            == 200
        )
        assert gateway.calls == [
            ("POST", "/permission/per_owned/reply", {"reply": "reject"})
        ]
    finally:
        stream.close()
        connection.close()


def test_bounded_event_queue_does_not_block_native_controller(gateway):
    subscriber = queue.Queue(1)
    gateway.instance.subscribers.add(subscriber)
    event = {
        "type": "session.status",
        "properties": {"sessionID": "ses_owned", "status": {"type": "idle"}},
    }
    gateway.instance.publish(event)
    gateway.instance.publish(event)
    assert subscriber.get_nowait() is None
    assert subscriber not in gateway.instance.subscribers


def test_registration_is_explicit_and_bound_to_native_session():
    instance = SessionGateway(lambda *_: {}, "/workspace", ("127.0.0.1", 0))
    try:
        with pytest.raises(Rejected):
            instance.validate_target("/config")
        with pytest.raises(ValueError, match="identity"):
            instance.register("ses_unknown")
        assert instance.session_id is None
    finally:
        instance.close()
