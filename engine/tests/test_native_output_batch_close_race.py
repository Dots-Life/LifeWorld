"""A native close cannot steal receipts from a claim's in-flight transfer."""

import asyncio
import json

import pytest

from lifeworld.time_runtime.daemon import NativeGuestService
from tests.test_native_guest_daemon import FixtureGuest


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_reader", [False, True])
async def test_close_waits_for_claim_delayed_before_daemon_admission(tmp_path, cancel_reader):
    from tests.test_native_output_batches import enqueue, runtime

    async with runtime(tmp_path) as run:
        enqueue(run.channel, b'{"type":"reply"}\n', 1)
        entered, deliver = asyncio.Event(), asyncio.Event()
        original = run.client._request

        async def delayed_claim(path, params=None, **kwargs):
            if path.endswith("/claim-output"):
                entered.set()
                await deliver.wait()
            return await original(path, params, **kwargs)

        run.client._request = delayed_claim
        reader = asyncio.create_task(run.process.receive_batch())
        await asyncio.wait_for(entered.wait(), 1)
        if cancel_reader:
            reader.cancel()
        closing = asyncio.create_task(run.process.close(force=True))
        try:
            await asyncio.sleep(0.05)
            assert not run.channel.closed, "close overtook an issued native output claim"
        finally:
            deliver.set()
            results = await asyncio.wait_for(
                asyncio.gather(reader, closing, return_exceptions=True), 3
            )
        if cancel_reader:
            assert isinstance(results[0], asyncio.CancelledError)
        else:
            assert results[0].outputs[0].receipt == 1
        assert results[1].kind == "exit"
        assert run.channel.returned == [1]
        assert run.channel.closed and not run.guest.clock.active
        assert run.service.failure is None


@pytest.mark.asyncio
async def test_close_serializes_after_claim_begin_and_device_ack(tmp_path):
    guest = FixtureGuest()

    async def factory():
        return guest

    service = NativeGuestService(
        factory, run_id="close-race", evidence_root=tmp_path / "evidence"
    )
    await service.start()
    opened = await service.dispatch(
        "/process/open",
        {
            "argv": ["fixture"],
            "env": {},
            "cwd": "/home/user",
            "process_user": "1000",
            "episode_primary": True,
        },
    )
    identity = opened["process_id"]
    channel = guest.processes[-1]
    channel.output(receipt=21)
    receipts = {21}
    entered, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    transition, acknowledge, close = (
        guest.clock.transition,
        channel.acknowledge,
        channel.close,
    )

    async def paused_begin(operation, owner, **kwargs):
        result = await transition(operation, owner, **kwargs)
        if operation == "begin" and owner == "output-batch:lease":
            entered.set()
            await release.wait()
        return result

    async def return_receipt(receipt):
        if receipt not in receipts:
            raise ValueError("close stole claim's original output receipt")
        receipts.remove(receipt)
        await acknowledge(receipt)

    async def reap_and_return_all(*, force=False):
        closing.set()
        result = await close(force=force)
        # Exact ProcessChannel._close ownership rule: reaped processes return
        # all remaining device buffers, not only an output batch's cached one.
        for receipt in tuple(receipts):
            await return_receipt(receipt)
        return result

    guest.clock.transition = paused_begin
    channel.acknowledge = return_receipt
    channel.close = reap_and_return_all
    claim = asyncio.create_task(
        service.mutate(
            f"/process/{identity}/claim-output",
            {
                "request_id": "claim",
                "params": {"sequence": 0, "lease_id": "lease", "wait_seconds": 0.1},
            },
        )
    )
    retire = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        retire = asyncio.create_task(
            service.mutate(
                f"/process/{identity}/close",
                {
                    "request_id": "retire",
                    "params": {"force": True},
                },
            )
        )
        await asyncio.sleep(0.02)
        assert not closing.is_set(), "close entered below the claim transaction lock"
        release.set()
        batch, exit_receipt = await asyncio.wait_for(asyncio.gather(claim, retire), 1)
        assert batch["lease_id"] == "lease"
        assert batch["outputs"][0]["receipt"] == 21
        assert exit_receipt["kind"] == "exit"
        assert channel.returned == [21]
        assert not receipts
        returned = await service.mutate(
            f"/process/{identity}/release-output",
            {
                "request_id": "release",
                "params": {"lease_id": "lease"},
            },
        )
        assert returned == {"released": True, "lease_id": "lease"}
        assert not guest.clock.active
    finally:
        release.set()
        await asyncio.gather(
            claim,
            *(tuple([retire]) if retire is not None else ()),
            return_exceptions=True,
        )
        await service.close()


@pytest.mark.asyncio
async def test_tiny_fragment_batches_transfer_suffix_without_dropping_actual_consumer(
    tmp_path,
):
    from lifeworld.time_runtime.process import Chunk
    from tests.test_native_guest_daemon import EPOCH
    from tests.test_native_output_batches import runtime, stdio

    async with runtime(tmp_path) as run:
        permission = {
            "type": "control_request",
            "request_id": "held-control",
            "request": {"subtype": "can_use_tool", "tool_name": "fixture"},
        }
        message = {"text": "中🙂" * 20}
        raw = json.dumps(message, ensure_ascii=False).encode() + b"\n"
        # Empty queue between receives guarantees each byte owns its own batch.
        fragments = [
            json.dumps(permission).encode() + b"\n",
            *[bytes([byte]) for byte in raw],
        ]
        index = 0

        async def one_fragment():
            nonlocal index
            index += 1
            return Chunk(fragments[index - 1], index, EPOCH + index)

        run.channel.receive = one_fragment
        maximum = 0
        transition = run.guest.clock.transition

        async def track(operation, identity, **kwargs):
            nonlocal maximum
            result = await transition(operation, identity, **kwargs)
            maximum = max(
                maximum,
                sum(
                    owner.startswith("output-batch:")
                    for owner in run.guest.clock.active
                ),
            )
            return result

        run.guest.clock.transition = track
        transport = await stdio(run, tmp_path)
        source = transport.read_messages()
        try:
            first = await anext(source)
            assert first == permission
            held = next(iter(run.guest.clock.active))
            result = await asyncio.wait_for(anext(source), 10)
            assert result == message
            assert result.world_time_ns == EPOCH + len(fragments)
            assert len(fragments) > 64
            assert run.channel.returned == list(range(1, len(fragments) + 1))
            assert held in run.guest.clock.active, (
                "suffix transfer lost the actual control consumer"
            )
            assert maximum <= 3, (
                "partial JSON accumulated one active anchor per fragment"
            )
            await transport.write(
                json.dumps(
                    {
                        "type": "control_response",
                        "response": {
                            "request_id": "held-control",
                            "subtype": "success",
                        },
                    }
                )
                + "\n"
            )
            assert held not in run.guest.clock.active
        finally:
            await source.aclose()
            await transport.close(force=True)
        assert not run.guest.clock.active
