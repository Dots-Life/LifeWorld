"""Real Engine time owner and HTTP WorldPort behind native admission cuts.

The participants are explicit scheduler fixtures; World settlement, message
timers, private HTTP handling, and the WorldPort cache are production code.
"""

import asyncio
from contextlib import asynccontextmanager
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lifeworld.core.native_time import NS
from lifeworld.server import http_api
from lifeworld.time_runtime.calendar import Calendar, Op
from lifeworld.time_runtime.gateway import GatewayRelays
from lifeworld.time_runtime.world_port import WorldPort
from tests.test_native_time_calendar import connect, wait
from tests.test_native_world_time import mail, scene


@asynccontextmanager
async def engine_calendar(
    monkeypatch, *, initial_mail=False, initial_wait=True, deadline_sec=None
):
    world, coordinator, _ = scene()
    if initial_mail:
        mail(world, delay=5)
    state = SimpleNamespace(
        world=world, coordinator=coordinator, _save=Mock(), sync=coordinator.sync
    )
    monkeypatch.setattr(http_api, "_get_state", lambda: state)
    server = http_api.CoordinatedThreadingHTTPServer(
        ("127.0.0.1", 0),
        http_api.PrivilegedHandler,
        state,
        coordinate_requests=False,
    )
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    port = WorldPort(
        f"http://127.0.0.1:{server.server_port}/native-time", {}, run_id="calendar-test"
    )
    calendar = None
    try:
        bound = await port.bind()
        host = [0]
        calendar = Calendar(
            bound["epoch_ns"],
            port.settle,
            port.next_event,
            participant_roles={1: "kernel"},
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=bound["resolution_ns"],
            world_deadline_ns=None
            if deadline_sec is None
            else bound["epoch_ns"] + deadline_sec * NS,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        if initial_wait:
            wait(calendar, peer, 100 * NS, flags=5)

        async def pace(seconds):
            host[0] = seconds * NS + NS // 5
            calendar._kick()
            async with asyncio.timeout(2):
                while calendar.now_ns < seconds * NS:
                    calendar._healthy()
                    await asyncio.sleep(0)

        yield world, coordinator, port, calendar, pace
    finally:
        if calendar is not None:
            await calendar.close()
        port.close()
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join(timeout=3)


async def native_timer(calendar, deadline):
    peer = next(iter(calendar._participants))
    peer.writer.flags = 1
    wait(calendar, peer, deadline)
    await calendar._drive_task
    calendar._healthy()
    run = next(row for row in reversed(peer.writer.messages) if row[0] == Op.RUN)
    assert run[2] == deadline
    calendar.handle(peer, Op.ACK, run[1], 0)


@pytest.mark.asyncio
async def test_world_deadline_drains_same_instant_mail_and_never_settles_later(
    monkeypatch,
):
    async with engine_calendar(
        monkeypatch, initial_mail=True, initial_wait=False, deadline_sec=5
    ) as values:
        world, _, port, calendar, _ = values
        delivered = []
        world.bus.subscribe(
            "CommunicationMessageDelivered",
            lambda event: delivered.append((event.at_sec, world.clock.seconds())),
            subscriber_name="communication",
        )
        peer = next(iter(calendar._participants))
        wait(calendar, peer, 100 * NS)
        await calendar._drive_task
        calendar._healthy()
        assert calendar.termination["relative_ns"] == 5 * NS
        assert world.clock.seconds() == 5
        assert delivered == [(5, 5)]
        calendar._pace_anchor = (6 * NS, calendar._host_now())
        wait(calendar, peer, 6 * NS)
        await calendar._drive_task
        calendar._healthy()
        assert calendar.now_ns == 6 * NS
        assert port.state["relative_ns"] == 5 * NS
        assert world.clock.seconds() == 5


@pytest.mark.asyncio
async def test_discrete_day_of_native_timers_settles_only_real_world_events(
    monkeypatch,
):
    async with engine_calendar(
        monkeypatch, initial_mail=True, initial_wait=False
    ) as values:
        world, _, port, calendar, _ = values
        delivered = []
        world.bus.subscribe(
            "CommunicationMessageDelivered",
            lambda event: delivered.append((event.at_sec, world.clock.seconds())),
            subscriber_name="communication",
        )
        # A parked OS exposes the earliest timer, including housekeeping. Each
        # RUN is real, but only the mail delivery at 5s requires a World RPC.
        deadlines = list(range(1, 61)) + list(range(120, 86_401, 60))
        for seconds in deadlines:
            await native_timer(calendar, seconds * NS)
        assert calendar.now_ns == 86_400 * NS
        assert calendar.grants == len(deadlines)
        assert calendar.world_settlements == 1
        assert port.state["request_sequence"] == 1
        assert delivered == [(5, 5)]
        assert world.clock.seconds() == 5

        # The returning app observes the native instant, never the old lazy
        # World clock. Transport can still park while admission is pending.
        observed = []

        async def read():
            async with calendar.operation("product:read-after-day", atomic=True):
                observed.append(world.clock.seconds())

        reading = asyncio.create_task(read())
        await asyncio.sleep(0)
        peer = next(iter(calendar._participants))
        wait(calendar, peer, 86_401 * NS)
        await asyncio.wait_for(reading, 2)
        assert observed == [86_400]
        assert calendar._failure is None


@pytest.mark.asyncio
async def test_discrete_product_write_inserts_event_inside_cached_empty_interval(
    monkeypatch,
):
    async with engine_calendar(monkeypatch, initial_wait=False) as values:
        world, coordinator, port, calendar, _ = values
        await native_timer(calendar, 3 * NS)
        assert world.clock.seconds() == 0
        assert await port.next_event() is None
        delivered = []
        world.bus.subscribe(
            "CommunicationMessageDelivered",
            lambda event: delivered.append((event.at_sec, world.clock.seconds())),
            subscriber_name="communication",
        )

        async def send():
            async with calendar.operation("product:discrete-mail-send", atomic=True):
                assert world.clock.seconds() == 3
                with coordinator.lifecycle("product:mail-send"):
                    mail(world, delay=2)

        sending = asyncio.create_task(send())
        await asyncio.sleep(0)
        peer = next(iter(calendar._participants))
        # The device parks with its next housekeeping timer while the app is
        # awaiting fresh admission. The new mail event is absent from the old
        # WorldPort cache until operation return forces a current-cut refresh.
        wait(calendar, peer, 4 * NS)
        await asyncio.wait_for(sending, 2)
        await calendar._drive_task
        run = next(row for row in reversed(peer.writer.messages) if row[0] == Op.RUN)
        assert run[2] == 4 * NS
        calendar.handle(peer, Op.ACK, run[1], 0)
        assert await port.next_event() == 5 * NS
        assert world.clock.seconds() == 3
        assert delivered == []
        await native_timer(calendar, 86_400 * NS)
        assert delivered == [(5, 5)]
        assert world.clock.seconds() == 5
        assert calendar.world_settlements == 3  # Admission, refresh, actual event.


@pytest.mark.asyncio
async def test_paced_product_read_materializes_real_world_at_current_cut(monkeypatch):
    async with engine_calendar(monkeypatch, initial_mail=True) as values:
        world, coordinator, port, calendar, pace = values
        await pace(3)
        assert world.clock.seconds() == 0
        async with calendar.operation("product:mail-read", atomic=True):
            with coordinator.lifecycle("product:mail-read"):
                coordinator.sync()
                assert world.clock.seconds() == 3
                assert (
                    world.get_system("communication").messages["mail-1"]["status"]
                    != "delivered"
                )
        await pace(6)
        async with calendar.operation("product:mail-read-after-timer", atomic=True):
            with coordinator.lifecycle("product:mail-read"):
                coordinator.sync()
                assert world.clock.seconds() == 6
                assert (
                    world.get_system("communication").messages["mail-1"]["status"]
                    == "delivered"
                )
        assert port.state["relative_ns"] == 6 * NS
        assert calendar._failure is None


@pytest.mark.asyncio
async def test_product_write_refreshes_cached_boundary_before_paced_progress(
    monkeypatch,
):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, port, calendar, pace = values
        await pace(3)
        async with calendar.operation("product:mail-send", atomic=True):
            assert world.clock.seconds() == 3
            assert await port.next_event() is None
            with coordinator.lifecycle("product:mail-send"):
                mail(world, delay=2)
        await pace(6)
        # The new 5s timer must run before native time passes its boundary,
        # despite the no-event cache inherited from the pre-write admission.
        assert (
            world.get_system("communication").messages["mail-1"]["status"]
            == "delivered"
        )
        assert world.clock.seconds() == 5
        async with calendar.operation("product:mail-read", atomic=True):
            assert world.clock.seconds() == 6
        assert calendar._failure is None


@pytest.mark.asyncio
async def test_product_read_waits_for_fresh_world_without_blocking_native_return(
    monkeypatch,
):
    async with engine_calendar(monkeypatch) as values:
        world, _, _, calendar, pace = values
        await pace(3)
        peer = next(iter(calendar._participants))
        calendar.handle(peer, Op.REQUEST, 20, 3 * NS)
        await calendar._drive_task
        run = next(row for row in reversed(peer.writer.messages) if row[0] == Op.RUN)
        calendar.handle(peer, Op.ACK, run[1], 0)
        assert not peer.waiting and world.clock.seconds() == 0
        observed = []

        async def read():
            async with calendar.operation("product:read-while-native-running"):
                observed.append(world.clock.seconds())

        reading = asyncio.create_task(read())
        try:
            await asyncio.sleep(0.01)
            assert observed == []
            # Native transport must be able to register its event and park
            # while the product caller awaits current-cut materialization.
            async with calendar.operation(
                "device:return", atomic=True, fresh_world=False
            ):
                wait(calendar, peer, 100 * NS, flags=5)
            await asyncio.wait_for(reading, 2)
            assert observed == [3]
            assert calendar._failure is None
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)


@pytest.mark.asyncio
async def test_same_second_product_commit_cannot_rewind_a_native_timer(monkeypatch):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, port, calendar, pace = values
        await pace(0)  # Supply 200ms of legitimate host elapsed time.
        async with calendar.operation("product:initial-read", atomic=True):
            assert port.state["relative_ns"] == 0
        peer = next(iter(calendar._participants))
        calendar.handle(peer, Op.REQUEST, 20, 100_000_000)
        await calendar._drive_task
        run = next(row for row in reversed(peer.writer.messages) if row[0] == Op.RUN)
        calendar.handle(peer, Op.ACK, run[1], 0)
        assert calendar.now_ns == 100_000_000
        assert port.state["relative_ns"] == 0
        async with calendar.operation("product:subsecond-mail-send"):
            with coordinator.lifecycle("product:mail-send"):
                mail(world, delay=2)
        wait(calendar, peer, 200_000_000, flags=5)
        await calendar._drive_task
        assert calendar._failure is None
        assert calendar.now_ns == 200_000_000
        assert port.state["relative_ns"] == 100_000_000
        assert await port.next_event() == 2 * NS
        run = next(row for row in reversed(peer.writer.messages) if row[0] == Op.RUN)
        calendar.handle(peer, Op.ACK, run[1], 0)
        wait(calendar, peer, 3 * NS, flags=5)
        await pace(3)
        assert (
            world.get_system("communication").messages["mail-1"]["status"]
            == "delivered"
        )
        assert world.clock.seconds() == 2
        assert calendar._failure is None


@pytest.mark.asyncio
async def test_product_http_owns_async_write_and_refreshes_real_world_timer(
    monkeypatch,
):
    async with engine_calendar(monkeypatch) as values:
        world, coordinator, _port, calendar, pace = values
        entered, release = asyncio.Event(), asyncio.Event()
        delivered = []
        world.bus.subscribe(
            "CommunicationMessageDelivered",
            lambda event: delivered.append((event.at_sec, world.clock.seconds())),
            subscriber_name="communication",
        )

        async def product(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                assert world.clock.seconds() == 3
                entered.set()
                # The write occurs after the request transport callback, as
                # happens when a real app waits for its body or backend work.
                await release.wait()
                with coordinator.lifecycle("product:mail-send"):
                    mail(world, delay=2)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                await writer.drain()
            finally:
                writer.close()

        upstream = await asyncio.start_server(product, "127.0.0.1", 0)
        target = {
            "port": 18080,
            "surface": "product",
            "upstream": {
                "url": f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}",
                "host_mode": "preserve",
                "headers": {},
                "forward_product_host": False,
            },
        }
        relay = GatewayRelays(
            "127.0.0.1",
            [target],
            product_time=lambda: calendar.epoch_ns + calendar.now_ns,
            product_operation=lambda: calendar.operation("product:http-mail-send"),
        )
        proxy = await asyncio.start_server(
            lambda reader, writer: relay.forward(reader, writer, target), "127.0.0.1", 0
        )
        writer = None
        try:
            await pace(3)
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", proxy.sockets[0].getsockname()[1]
            )
            await asyncio.sleep(0.01)
            assert world.clock.seconds() == 0
            assert not calendar._operations  # Idle preconnect owns no work.
            writer.write(
                b"POST /mail HTTP/1.1\r\nHost: mail.app\r\nContent-Length: 0\r\n\r\n"
            )
            await writer.drain()
            await asyncio.wait_for(entered.wait(), 2)
            assert "product:http-mail-send" in calendar._world_operations
            release.set()
            assert (await asyncio.wait_for(reader.read(), 2)).endswith(b"OK")
            assert "product:http-mail-send" not in calendar._operations
            await pace(6)
            assert delivered == [(5, 5)]
            async with calendar.operation("product:read-after-http-write", atomic=True):
                assert world.clock.seconds() == 6
            assert calendar._failure is None
        finally:
            release.set()
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            proxy.close()
            upstream.close()
            await proxy.wait_closed()
            await upstream.wait_closed()
            await relay.close()
