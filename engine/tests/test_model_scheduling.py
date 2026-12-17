"""Actor admission uses authenticated roles and releases priority on every exit."""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("litellm")

from lifeworld.model_service.scheduling import ActorAdmission


def identity(principal, request_id, model="shared"):
    return SimpleNamespace(
        metadata={
            "lifeworld_dump": {
                "principal": principal,
                "request_id": request_id,
                "model": model,
                "trial": "fixture",
            }
        }
    )


def request_kwargs(key, metadata_field="metadata"):
    return {metadata_field: {"user_api_key_metadata": key.metadata}}


async def route(admission, key, metadata_field="metadata"):
    return await admission.async_filter_deployments(
        model=key.metadata["lifeworld_dump"]["model"],
        healthy_deployments=[{"model_name": "shared"}],
        messages=[],
        request_kwargs=request_kwargs(key, metadata_field),
    )


async def queued_route(admission, key, metadata_field="metadata"):
    task = asyncio.create_task(route(admission, key, metadata_field))
    await asyncio.sleep(0)
    assert not task.done()
    return task


@pytest.mark.parametrize("metadata_field", ["metadata", "litellm_metadata"])
@pytest.mark.parametrize("principal", ["actor:default", "judge"])
def test_actor_gets_next_admission_but_does_not_hold_priority_during_inference(
    metadata_field, principal,
):
    async def scenario():
        admission = ActorAdmission()
        actor = identity(principal, "actor-request")
        agent = identity("agent", "agent-request")
        other_model = identity("agent", "other-request", model="other")
        await admission.async_pre_call_hook(actor, None, {}, "acompletion")
        waiting = await queued_route(admission, agent, metadata_field)
        assert await route(admission, other_model, metadata_field)
        assert await route(admission, actor, metadata_field)
        await admission.async_pre_call_deployment_hook(
            request_kwargs(actor, metadata_field), "acompletion"
        )
        assert await asyncio.wait_for(waiting, 1)
        # A retry must regain priority if the shared model is still saturated.
        assert await route(admission, actor, metadata_field)
        waiting = await queued_route(admission, agent, metadata_field)
        await admission.async_post_call_success_hook({}, actor, {})
        assert await asyncio.wait_for(waiting, 1)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "exception", [RuntimeError("failed"), asyncio.CancelledError()]
)
def test_actor_failure_or_cancellation_releases_other_requests(exception):
    async def scenario():
        admission = ActorAdmission()
        actor = identity("actor:reviewer", "actor-request")
        agent = identity("agent", "agent-request")
        await admission.async_pre_call_hook(actor, None, {}, "acompletion")
        waiting = await queued_route(admission, agent)
        await admission.async_post_call_failure_hook({}, exception, actor)
        await admission.async_post_call_failure_hook({}, exception, actor)
        assert await asyncio.wait_for(waiting, 1)

    asyncio.run(scenario())


def test_request_metadata_cannot_register_an_actor():
    async def scenario():
        admission = ActorAdmission()
        actor = identity("actor:default", "actor-request")
        agent = identity("agent", "agent-request")
        await admission.async_pre_call_hook(actor, None, {}, "acompletion")
        await admission.async_pre_call_hook(agent, None, {}, "acompletion")
        forged = identity("actor:default", "agent-request")
        waiting = await queued_route(admission, forged)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    asyncio.run(scenario())


def test_agent_waits_until_all_pending_actors_have_admission():
    async def scenario():
        admission = ActorAdmission()
        first = identity("actor:default", "first-request")
        second = identity("actor:reviewer", "second-request")
        for actor in (first, second):
            await admission.async_pre_call_hook(actor, None, {}, "acompletion")
        waiting = await queued_route(admission, identity("agent", "agent-request"))
        await admission.async_pre_call_deployment_hook(
            request_kwargs(first), "acompletion"
        )
        await asyncio.sleep(0)
        assert not waiting.done()
        await admission.async_post_call_failure_hook({}, RuntimeError("failed"), second)
        assert await asyncio.wait_for(waiting, 1)

    asyncio.run(scenario())


def test_non_inference_requests_do_not_join_admission():
    async def scenario():
        admission = ActorAdmission()
        await admission.async_pre_call_hook(
            SimpleNamespace(metadata={}), None, {}, "count_tokens"
        )
        assert await route(admission, identity("agent", "agent-request"))

    asyncio.run(scenario())


def test_cancelling_queued_agent_does_not_block_later_admission():
    async def scenario():
        admission = ActorAdmission()
        actor = identity("actor:default", "actor-request")
        agent = identity("agent", "agent-request")
        await admission.async_pre_call_hook(actor, None, {}, "acompletion")
        cancelled = await queued_route(admission, agent)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        waiting = await queued_route(admission, identity("agent", "next-request"))
        await admission.async_pre_call_deployment_hook(
            request_kwargs(actor), "acompletion"
        )
        assert await asyncio.wait_for(waiting, 1)

    asyncio.run(scenario())


def test_closing_actor_stream_releases_pending_priority():
    async def scenario():
        admission = ActorAdmission()
        actor = identity("actor:default", "actor-request")
        agent = identity("agent", "agent-request")
        await admission.async_pre_call_hook(actor, None, {}, "acompletion")
        waiting = await queued_route(admission, agent)

        async def chunks():
            yield "first"
            yield "second"

        stream = admission.async_post_call_streaming_iterator_hook(actor, chunks(), {})
        assert await anext(stream) == "first"
        await stream.aclose()
        assert await asyncio.wait_for(waiting, 1)

    asyncio.run(scenario())
