import asyncio

import pytest

from lifeworld.model_service.stream_admission import StreamAdmission
from lifeworld.model_service.stream_admission import stream_admission_state


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, ValueError("premature EOF")])
async def test_empty_success_stream_is_retryable_before_headers(failure):
    sent = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive, output):
        await output({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        if failure:
            raise failure
        await output({"type": "http.response.body", "body": b"", "more_body": False})

    await StreamAdmission(app)({"type": "http"}, None, send)
    assert sent[0]["status"] == 502
    assert len(sent) == 2
    assert b"api_error" in sent[1]["body"]


@pytest.mark.asyncio
async def test_delivered_prefix_is_not_replaced_or_replayed():
    sent = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive, output):
        await output({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await output({"type": "http.response.body", "body": b"data: partial\n\n", "more_body": True})
        raise ValueError("partial response lost")

    with pytest.raises(ValueError, match="partial response"):
        await StreamAdmission(app)({"type": "http"}, None, send)
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == b"data: partial\n\n"
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_client_cancellation_is_not_a_retryable_provider_error():
    sent = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive, output):
        await output({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await StreamAdmission(app)({"type": "http"}, None, send)
    assert not sent


@pytest.mark.asyncio
async def test_owned_empty_failure_is_not_hidden_in_a_success_sse_envelope():
    sent = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive, output):
        await output({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        stream_admission_state.get()["empty_failure"] = True
        await output({"type": "http.response.body", "body": b"event: error\ndata: {}\n\n"})

    await StreamAdmission(app)({"type": "http"}, None, send)
    assert sent[0]["status"] == 502
    assert stream_admission_state.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status,content_type,body", [(200, b"application/json", b"{}"), (413, b"application/json", b"error"), (200, b"text/event-stream", b"data: [DONE]\n\n")])
async def test_valid_and_non_stream_responses_are_unchanged(status, content_type, body):
    original = [{"type": "http.response.start", "status": status, "headers": [(b"content-type", content_type)]}, {"type": "http.response.body", "body": body}]
    sent = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive, output):
        for message in original:
            await output(message)

    await StreamAdmission(app)({"type": "http"}, None, send)
    assert sent == original
