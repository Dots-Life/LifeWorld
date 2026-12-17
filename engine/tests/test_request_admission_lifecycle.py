"""A granted request must not wait forever for its disconnect poller to stop."""

import asyncio
from types import SimpleNamespace

from lifeworld.model_service import request_admission


def test_granted_admission_joins_poller_that_suppresses_cancel(monkeypatch, tmp_path):
    monkeypatch.setattr(request_admission, "state_root", lambda: tmp_path)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        swallowed = []

        async def is_disconnected():
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Starlette polls ASGI receive inside an already-cancelled
                # AnyIO CancelScope. A concurrent external cancel can be
                # suppressed there; it is not a durable stop instruction.
                swallowed.append(True)
                return False
            return True

        async def readline():
            await entered.wait()
            return b'{"status":"admitted"}\n'

        async def drain():
            pass

        writer = SimpleNamespace(write=lambda _: None, drain=drain)

        async def connection(_):
            return SimpleNamespace(readline=readline), writer

        monkeypatch.setattr(asyncio, "open_unix_connection", connection)
        token = request_admission.request_leases.set([])
        task = asyncio.create_task(request_admission.admit_request(
            {"model": "fixture", "principal": "agent"},
            SimpleNamespace(is_disconnected=is_disconnected),
        ))
        try:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            completed_before_release = task in done
        finally:
            release.set()
            await asyncio.wait_for(task, 1)
            request_admission.request_leases.reset(token)
        assert swallowed
        assert completed_before_release, "granted inference is stranded in poller cleanup"

    asyncio.run(scenario())
