"""Prioritize waiting Actor and Judge calls within shared model limits.

Only authenticated role identities register actors. Native Router retries own
quota recovery; admission waits do not spend their retry budget or any tokens.
An actor yields its priority as soon as a provider attempt starts, and regains
it when a retry needs routing. Final response, failure and cancellation retire
the request and wake waiting clients. Native HTTP disconnect handling cancels
admission waits. This quota-retry priority is process-local. Shared request capacity and queued
role priority belong to the admission service. Rate-quota models explicitly
require a single worker until a shared native rate backend is configured.
"""

from __future__ import annotations

import asyncio

from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.litellm_logging import StandardLoggingPayloadSetup


def _identity(kwargs):
    metadata = StandardLoggingPayloadSetup.merge_litellm_metadata(
        kwargs.get("litellm_params") or kwargs
    )
    return (metadata.get("user_api_key_metadata") or {}).get("lifeworld_dump")


class ActorAdmission(CustomLogger):
    def __init__(self):
        super().__init__()
        self._actors: dict[str, str] = {}
        self._waiting: set[str] = set()
        self._changed = asyncio.Condition()

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        identity = user_api_key_dict.metadata.get("lifeworld_dump")
        if identity is not None and (
            identity["principal"].startswith("actor:") or identity["principal"] == "judge"
        ):
            async with self._changed:
                request_id = identity["request_id"]
                self._actors[request_id] = identity["model"]
                self._waiting.add(request_id)
        return None

    async def async_filter_deployments(
        self,
        model,
        healthy_deployments,
        messages,
        request_kwargs=None,
        parent_otel_span=None,
    ):
        identity = _identity(request_kwargs or {})
        if identity is None:
            return healthy_deployments
        request_id = identity["request_id"]
        async with self._changed:
            if request_id in self._actors:
                self._waiting.add(request_id)
            else:
                await self._changed.wait_for(
                    lambda: all(
                        self._actors[waiting] != identity["model"]
                        for waiting in self._waiting
                    )
                )
        return healthy_deployments

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        identity = _identity(kwargs)
        if identity is not None:
            async with self._changed:
                self._waiting.discard(identity["request_id"])
                self._changed.notify_all()
        return None

    async def _finish(self, identity):
        if identity is not None:
            async with self._changed:
                request_id = identity["request_id"]
                self._waiting.discard(request_id)
                self._actors.pop(request_id, None)
                self._changed.notify_all()

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        await self._finish(user_api_key_dict.metadata.get("lifeworld_dump"))
        return response

    async def async_post_call_failure_hook(
        self, request_data, original_exception, user_api_key_dict, traceback_str=None
    ):
        await self._finish(user_api_key_dict.metadata.get("lifeworld_dump"))
        return None

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict, response, request_data
    ):
        try:
            async for chunk in response:
                yield chunk
        finally:
            await self._finish(user_api_key_dict.metadata.get("lifeworld_dump"))


actor_admission = ActorAdmission()
