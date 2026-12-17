"""Do not acknowledge an SSE response before it contains any response bytes.

An empty 200 stream is not a model result. Return 502 before committing headers
so the native harness can retry its exact request. Never retry here or replace
an already delivered prefix; its failure remains in the delivery audit.
"""

from contextvars import ContextVar
import json


stream_admission_state = ContextVar("model_stream_admission", default=None)


class StreamAdmission:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        pending = None
        rejected = False
        state = {}
        token = stream_admission_state.set(state)

        async def reject():
            nonlocal pending, rejected
            pending, rejected = None, True
            body = json.dumps({
                "type": "error", "error": {
                    "type": "api_error", "message": "Model stream ended before any response data; retry the request.",
                },
            }).encode()
            await send({"type": "http.response.start", "status": 502, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            ]})
            await send({"type": "http.response.body", "body": body})

        async def output(message):
            nonlocal pending
            if rejected:
                return
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers", []))
                if 200 <= message["status"] < 300 and headers.get(b"content-type", b"").startswith(b"text/event-stream"):
                    pending = message
                    return
            if pending is not None and message["type"] == "http.response.body":
                # LiteLLM catches iterator errors and serializes an SSE error.
                # The owned callback marks failures before any upstream bytes;
                # never infer that status from model-generated text.
                if state.get("empty_failure"):
                    await reject()
                    return
                elif message.get("body"):
                    headers = pending
                    pending = None
                    await send(headers)
                elif not message.get("more_body", False):
                    await reject()
                    return
                else:
                    return
            await send(message)

        try:
            await self.app(scope, receive, output)
        except Exception:
            if pending is None:
                raise
            await reject()
        else:
            if pending is not None:
                await reject()
        finally:
            stream_admission_state.reset(token)
