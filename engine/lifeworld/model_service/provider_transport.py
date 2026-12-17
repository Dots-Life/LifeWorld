"""Byte admission at the encoded HTTP body of the pinned LiteLLM adapters."""

from contextvars import ContextVar
import hashlib
import json

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler


_attempt = ContextVar("lifeworld_provider_attempt", default=None)


class AdmissionTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner, admit, respond):
        self.inner, self.admit, self.respond = inner, admit, respond

    async def handle_async_request(self, request):
        rejection = await self.admit(request)
        if rejection is not None:
            return rejection
        return await self.respond(self.inner, request)

    async def aclose(self):
        await self.inner.aclose()


class ProviderTransport:
    """A pooled provider client; attempt context follows concurrent async tasks."""

    def __init__(self):
        self.client = None

    def bind(self, *, identity, call_id, limit, record, record_response=None):
        _attempt.set((identity, call_id, limit, record, record_response))
        if self.client is None:
            self.client = AsyncHTTPHandler()
            client = self.client.client
            # Preserve the pinned handler's TLS/pooling/proxy configuration.
            # HTTPX exposes transport injection only at construction; wrap its
            # configured transports here, including environment proxy mounts.
            # Returning 413 at this boundary is essential: the OpenAI SDK treats
            # exceptions from request event hooks as retryable connection errors.
            client._transport = AdmissionTransport(
                client._transport, self.admit, self.respond
            )
            client._mounts = {
                pattern: AdmissionTransport(transport, self.admit, self.respond)
                if transport
                else None
                for pattern, transport in client._mounts.items()
            }
            # custom_openai uses OpenAI's SDK in the pinned release. Its
            # documented HTTP-client slot shares the same encoded-body hook.
            if litellm.aclient_session is not None:
                raise RuntimeError(
                    "provider byte admission requires ownership of the SDK HTTP client"
                )
            litellm.aclient_session = self.client.client
        return self.client

    async def admit(self, request):
        attempt = _attempt.get()
        if attempt is None:
            raise RuntimeError("provider request is missing its byte-admission owner")
        identity, call_id, limit, record, _ = attempt
        # HTTPX has completed the provider adapter's serialization. Measuring
        # this content includes escaping and whitespace, unlike compact JSON.
        body = await request.aread()
        size = len(body)
        await record(identity, call_id, size, hashlib.sha256(body).hexdigest(), limit)
        if limit is not None and size > limit:
            from .capacity import capacity_request

            capacity = capacity_request.get()
            if capacity is not None and capacity.get("identity") == identity:
                capacity["rejection"] = (size, limit)
            return httpx.Response(
                413,
                request=request,
                json={
                    "error": {
                        "type": "request_too_large",
                        "message": f"Request exceeds the maximum size of {limit} bytes.",
                    },
                },
            )
        return None

    async def respond(self, transport, request):
        identity, call_id, _limit, _record, record_response = _attempt.get()
        if (
            isinstance(identity, dict)
            and request.url.path.endswith("/messages")
            and json.loads(request.content).get("stream") is True
        ):
            if record_response is None:
                raise RuntimeError(
                    "message response admission requires evidence ownership"
                )
            from .provider_stream import ParticipantResponseGate

            return await ParticipantResponseGate(record_response).send(
                transport, request, identity=identity, call_id=call_id
            )
        return await transport.handle_async_request(request)


provider_transport = ProviderTransport()
