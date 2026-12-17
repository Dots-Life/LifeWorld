"""Native calendar admission/fence tests; real Linux probes exercise the wire."""

import asyncio
import os
from pathlib import Path
import tempfile
import unittest

from lifeworld.time_runtime.calendar import Calendar, MESSAGE, NO_EVENT, Op, Participant
from lifeworld.time_runtime.channel import ClockClient
from lifeworld.time_runtime.control import ControlServer


class Writer:
    def __init__(self, calendar):
        self.calendar = calendar
        self.messages = []
        self.on_run = None
        self.closed = False
        self.peer = None
        self.flags = 1

    def write(self, data):
        item = MESSAGE.unpack(data)
        self.messages.append(item)
        if item[0] == Op.BROADCAST:
            self.calendar.handle(self.peer, Op.ACK, item[1], self.flags)
        elif item[0] == Op.DEADLINE_CAPABILITY:
            self.calendar.handle(self.peer, Op.ACK, item[1], 1000)
        elif item[0] == Op.WORLD_DEADLINE:
            self.calendar.handle(self.peer, Op.ACK, item[1], item[2])

    async def drain(self):
        if self.on_run and self.messages[-1][0] == Op.RUN:
            callback, self.on_run = self.on_run, None
            await callback()

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def connect(calendar, identity=1):
    writer = Writer(calendar)
    peer = Participant(writer)
    writer.peer = peer
    calendar._participants.add(peer)
    calendar.handle(peer, Op.START, 1, identity)
    return peer, writer


def wait(calendar, peer, deadline, flags=1):
    calendar.handle(peer, Op.REQUEST, 2, deadline)
    calendar.handle(peer, Op.WAIT, 3, flags)


def clock(settle, next_event=lambda: None, **options):
    async def commit(cut, minimum):
        await asyncio.to_thread(settle, cut)
        return cut

    async def state():
        return next_event()

    return Calendar(0, commit, state, participant_roles={1: "kernel"}, **options)


class CalendarTests(unittest.IsolatedAsyncioTestCase):
    async def test_deadline_stops_before_sleep_and_pins_world_during_cleanup(self):
        cuts = []
        calendar = clock(cuts.append, world_deadline_ns=10_000_000_000)
        peer, writer = connect(calendar)
        wait(calendar, peer, 100_000_000_000)
        await calendar._drive_task
        calendar._healthy()
        self.assertEqual(cuts, [10_000_000_000])
        self.assertEqual(calendar.termination["reason"], "world_deadline")
        self.assertEqual(calendar.termination["world_time_ns"], 10_000_000_000)
        terminal_index = next(
            i for i, m in enumerate(writer.messages) if m[0] == Op.WORLD_DEADLINE
        )
        run_index = next(i for i, m in enumerate(writer.messages) if m[0] == Op.RUN)
        self.assertLess(terminal_index, run_index)
        self.assertEqual(writer.messages[run_index][2], 10_000_000_000)
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            calendar.require_business_open()
        calendar._pace_anchor = (15_000_000_000, calendar._host_now())
        wait(calendar, peer, 15_000_000_000)
        await calendar._drive_task
        self.assertEqual(calendar.now_ns, 15_000_000_000)
        self.assertEqual(cuts, [10_000_000_000])
        await calendar.close()

    async def test_deadline_settles_due_business_before_terminal_fence(self):
        cuts = []
        due = [5_000_000_000, 10_000_000_000, 11_000_000_000]

        def settle(cut):
            cuts.append(cut)
            while due and due[0] <= cut:
                due.pop(0)

        calendar = clock(
            settle, lambda: due[0] if due else None, world_deadline_ns=10_000_000_000
        )
        peer, _ = connect(calendar)
        wait(calendar, peer, 100_000_000_000)
        await calendar._drive_task
        calendar._healthy()
        self.assertEqual(cuts, [5_000_000_000, 10_000_000_000])
        self.assertEqual(due, [11_000_000_000])
        await calendar.close()

    async def test_paced_cpu_cannot_cross_world_deadline(self):
        cuts = []
        calendar = clock(
            cuts.append, world_deadline_ns=1_000_000_000, host_monotonic_ns=lambda: 0
        )
        calendar._pace_anchor = (2_000_000_000, 0)
        peer, writer = connect(calendar)
        writer.flags = 0
        wait(calendar, peer, 4_000_000_000, flags=0)
        await calendar._drive_task
        self.assertEqual(cuts, [1_000_000_000])
        self.assertEqual(calendar.now_ns, 1_000_000_000)
        self.assertIsNotNone(calendar.termination)
        await calendar.close()

    async def test_parked_kernel_irq_crosses_a_grant_to_network_device(self):
        host = [0]

        async def state():
            return None

        async def settle(ceiling, minimum):
            return ceiling

        calendar = Calendar(
            0,
            settle,
            state,
            participant_roles={1: "kernel", 2: "device"},
            host_monotonic_ns=lambda: host[0],
        )
        kernel, kernel_writer = connect(calendar, 1)
        device, device_writer = connect(calendar, 2)
        calendar.handle(kernel, Op.GET, 10, 0)
        wait(calendar, kernel, 200, flags=5)
        wait(calendar, device, 100)
        host[0] = 1000
        await calendar._drive_task
        self.assertEqual(calendar.now_ns, 100)
        self.assertTrue(kernel.waiting)
        self.assertFalse(kernel.outstanding)

        # Replays the actual UBD GET -> network RUN -> kernel REQUEST order.
        calendar.handle(kernel, Op.REQUEST, 11, 0)
        self.assertEqual(kernel.requested_ns, 100)
        self.assertFalse(any(m[0] == Op.RUN for m in kernel_writer.messages))
        with self.assertRaisesRegex(RuntimeError, "ungranted instant"):
            calendar.handle(kernel, Op.UPDATE, 12, 0)

        run = next(m for m in device_writer.messages if m[0] == Op.RUN)
        calendar.handle(device, Op.ACK, run[1], 0)
        wait(calendar, device, NO_EVENT)
        await calendar._drive_task
        self.assertEqual(
            [m[2] for m in kernel_writer.messages if m[0] == Op.RUN], [100]
        )
        self.assertIsNone(calendar._failure)
        await calendar.close()

    async def test_io_deadline_crossing_unacknowledged_run_expires_at_new_cut(self):
        calendar = clock(lambda _: None)
        peer, writer = connect(calendar)
        calendar.handle(peer, Op.GET, 10, 0)
        wait(calendar, peer, 100)
        await calendar._drive_task
        run = next(item for item in writer.messages if item[0] == Op.RUN)

        # The IRQ observed 0 before the concurrent RUN reached its reader.
        calendar.handle(peer, Op.REQUEST, 11, 0)
        self.assertEqual(peer.requested_ns, 100)
        self.assertEqual(calendar.now_ns, 100)
        self.assertEqual(calendar.grants, 1)
        with self.assertRaisesRegex(RuntimeError, "ungranted instant"):
            calendar.handle(peer, Op.UPDATE, 12, 0)

        calendar.handle(peer, Op.ACK, run[1], 0)
        with self.assertRaisesRegex(RuntimeError, "before the admitted cut"):
            calendar.handle(peer, Op.REQUEST, 13, 0)
        await calendar.close()

    async def test_inflight_run_does_not_accept_older_than_reported_time(self):
        calendar = clock(lambda _: None)
        peer, writer = connect(calendar)
        wait(calendar, peer, 100)
        await calendar._drive_task
        run = next(item for item in writer.messages if item[0] == Op.RUN)
        calendar.handle(peer, Op.ACK, run[1], 0)
        wait(calendar, peer, 200)
        await calendar._drive_task
        with self.assertRaisesRegex(RuntimeError, "before the admitted cut"):
            calendar.handle(peer, Op.REQUEST, 14, 99)
        self.assertEqual(calendar.now_ns, 200)
        await calendar.close()

    async def test_io_deadline_during_settlement_waits_for_actual_cut(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def state():
            return 100

        async def settle(ceiling, minimum):
            self.assertEqual((ceiling, minimum), (100, 0))
            entered.set()
            await release.wait()
            return 40

        calendar = Calendar(0, settle, state, participant_roles={1: "kernel"})
        peer, writer = connect(calendar)
        wait(calendar, peer, 100)
        await entered.wait()
        calendar.handle(peer, Op.REQUEST, 15, 0)
        self.assertEqual(peer.requested_ns, 100)
        self.assertFalse(any(m[:2] == (Op.ACK, 15) for m in writer.messages))
        release.set()
        await calendar._drive_task
        self.assertIsNone(calendar._failure)
        self.assertEqual(calendar.now_ns, 40)
        self.assertIn((Op.ACK, 15, 0), writer.messages)
        self.assertEqual([m[2] for m in writer.messages if m[0] == Op.RUN], [40])
        await calendar.close()

    async def test_participant_changes_revoke_previous_wait_eligibility(self):
        calendar = clock(lambda _: self.fail("inspection must not settle World"))
        peer, _ = connect(calendar)
        peer.waiting = True
        peer.requested_ns = 600
        for flags, eligible in (
            (1, True),
            (3, False),
            (5, False),
            (7, False),
            (0, False),
            (1, True),
        ):
            peer.wait_flags = flags
            calendar._publish()
            self.assertEqual(calendar._authority.inspect()[1].may_jump, eligible)
        peer.requested_ns = 300
        calendar._publish()
        self.assertEqual(calendar._authority.inspect()[1].deadline_ns, 300)
        peer.connected = False
        calendar._publish()
        self.assertFalse(calendar._authority.inspect()[1].may_jump)
        await calendar.close()

    async def test_profile_accounts_exclusive_phases_without_changing_grants(self):
        results = []
        for enabled in (False, True):
            host = [0]
            calendar = clock(
                lambda _: None, host_monotonic_ns=lambda: host[0], profile_time=enabled
            )
            peer, writer = connect(calendar)
            host[0] = 10
            wait(calendar, peer, 1000)
            await calendar._drive_task
            results.append((calendar.now_ns, calendar.grants, list(writer.messages)))
            profile = calendar.diagnostics()["profile"]
            if enabled:
                self.assertEqual(sum(profile["phase_host_ns"].values()), 10)
            else:
                self.assertEqual(profile["phase_host_ns"], {})
            await calendar.close()
        self.assertEqual(results[0], results[1])

    async def test_update_must_match_current_grant_even_after_kernel_preemption(self):
        calendar = clock(lambda _: None)
        peer, writer = connect(calendar)
        for deadline in (334_670_000_001, 334_680_000_001):
            wait(calendar, peer, deadline)
            await calendar._drive_task
            calendar.handle(peer, Op.ACK, writer.messages[-1][1], 0)
        for invalid in (334_670_000_001, 334_690_000_001):
            with self.assertRaisesRegex(RuntimeError, "ungranted instant"):
                calendar.handle(peer, Op.UPDATE, 10, invalid)
        calendar.handle(peer, Op.UPDATE, 11, 334_680_000_001)
        self.assertEqual(calendar.now_ns, 334_680_000_001)
        await calendar.close()

    async def test_close_retires_buffered_participant_bytes_without_false_failure(self):
        for data in (MESSAGE.pack(Op.START, 1, 1), b"\x01"):
            with self.subTest(data=data):
                calendar = clock(lambda _: self.fail("closed clock committed time"))
                reader, writer = asyncio.StreamReader(), Writer(calendar)
                serving = asyncio.create_task(calendar.serve(reader, writer))
                await asyncio.sleep(0)
                await calendar.close()
                reader.feed_data(data)
                reader.feed_eof()
                await serving
                self.assertIsNone(calendar._failure)
                self.assertEqual(calendar.now_ns, 0)
                self.assertTrue(writer.closed)

    async def test_diagnostics_preserve_failed_clock_without_admitting_work(self):
        calendar = clock(lambda _: self.fail("diagnostics committed World time"))
        peer, _ = connect(calendar)
        wait(calendar, peer, NO_EVENT, flags=3)
        calendar.fail(RuntimeError("original execution failure"))
        before = (calendar.now_ns, calendar._revision, list(calendar.trace))
        evidence = calendar.diagnostics()
        self.assertEqual(evidence["failure"], "original execution failure")
        self.assertEqual(evidence["participants"][0]["wait_flags"], 3)
        self.assertEqual(
            (calendar.now_ns, calendar._revision, list(calendar.trace)), before
        )
        await calendar.close()

    async def test_closed_clock_retires_existing_operation_without_advancing(self):
        calendar = clock(lambda _: self.fail("teardown committed World time"))
        operation = calendar.operation("product:closing-request")
        await operation.__aenter__()
        await calendar.close()
        await operation.__aexit__(asyncio.CancelledError, asyncio.CancelledError(), None)
        self.assertEqual(calendar.now_ns, 0)
        self.assertEqual(calendar._operations, {})
        self.assertIn(operation.identity, calendar._retired_operations)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            calendar.operation("product:new-request")

    async def test_close_before_operation_entry_rejects_body_and_retires_owner(self):
        calendar = clock(lambda _: self.fail("teardown committed World time"))
        operation = calendar.operation("product:queued-request")
        await calendar.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            async with operation:
                self.fail("closed clock admitted a request")
        self.assertEqual(calendar._operations, {})
        self.assertEqual(calendar.now_ns, 0)

    async def test_failed_open_clock_still_rejects_operation_completion(self):
        calendar = clock(lambda _: None)
        operation = calendar.operation("product:failed-request")
        await operation.__aenter__()
        error = RuntimeError("real World failure")
        calendar.fail(error)
        with self.assertRaisesRegex(RuntimeError, "has failed") as caught:
            await operation.__aexit__(None, None, None)
        self.assertIs(caught.exception.__cause__, error)
        self.assertEqual(calendar._operations, {})
        await calendar.close()

    async def test_external_wait_commits_elapsed_time_without_waking_guest(self):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 3
        host[0] = 3_200_000_000
        wait(calendar, peer, 600_000_000_000, flags=3)
        async with asyncio.timeout(2):
            while calendar.now_ns < 3_000_000_000:
                await asyncio.sleep(0.001)
        self.assertEqual(cuts, [])
        self.assertFalse(any(row[0] == Op.RUN for row in writer.messages))
        self.assertGreaterEqual(calendar.paced_world_deferrals, 3)
        diagnostics = calendar.diagnostics()
        self.assertEqual(
            diagnostics["last_drive_decision"]["reason"], "PACED_WORLD_DEFERRED"
        )
        self.assertIn("kernel:1:external", diagnostics["blockers"])
        await calendar.close()

    async def test_fast_forward_preserves_time_spent_settling_the_cut(self):
        host = [0]

        cuts = []

        def settle(cut):
            cuts.append(cut)
            host[0] += 5_000_000_000

        calendar = clock(
            settle,
            lambda: 600_000_000_000 if not cuts else None,
            host_monotonic_ns=lambda: host[0],
        )
        peer, writer = connect(calendar)
        host[0] = 1_000_000_000
        wait(calendar, peer, 600_000_000_000)
        await calendar._drive_task
        self.assertEqual(calendar.now_ns, 600_000_000_000)
        self.assertEqual(calendar.realtime_ns(), 605_000_000_000)
        self.assertTrue(
            any(
                row[0] == Op.BROADCAST and row[2] == 605_000_000_000
                for row in writer.messages
            )
        )
        self.assertTrue(
            any(
                row[0] == Op.RUN and row[2] == 600_000_000_000
                for row in writer.messages
            )
        )
        await calendar.close()

    async def test_passive_computer_discovers_world_time_without_guest_wakeup(self):
        host = [0]
        cuts = []
        calendar = clock(cuts.append, host_monotonic_ns=lambda: host[0])
        peer, writer = connect(calendar)
        host[0] = 2_100_000_000
        wait(calendar, peer, NO_EVENT)
        async with asyncio.timeout(2):
            while calendar.paced_world_deferrals < 2:
                await asyncio.sleep(0.001)
        self.assertEqual(cuts, [])
        self.assertFalse(any(row[0] == Op.RUN for row in writer.messages))
        await calendar.close()

    async def test_short_and_multi_day_sleeps_use_the_same_discrete_cut(self):
        for seconds in (30, 2 * 86400):
            with self.subTest(seconds=seconds):
                cuts = []
                calendar = clock(cuts.append)
                peer, writer = connect(calendar)
                deadline = seconds * 1_000_000_000
                wait(calendar, peer, deadline)
                await calendar._drive_task
                self.assertEqual(cuts, [])
                self.assertEqual(
                    [row[2] for row in writer.messages if row[0] == Op.RUN],
                    [deadline],
                )
                self.assertEqual(
                    calendar.diagnostics()["last_drive_decision"]["reason"],
                    "DISCRETE_WORLD_DEFERRED",
                )
                await calendar.close()

    async def test_paced_blocked_wait_settles_when_world_boundary_arrives(self):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            lambda: 3_000_000_000 if not cuts else None,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        host[0] = 3_200_000_000
        wait(calendar, peer, 10_000_000_000, flags=5)
        async with asyncio.timeout(2):
            while not cuts:
                await asyncio.sleep(0.001)
        self.assertEqual(cuts, [3_000_000_000])
        self.assertGreater(calendar.paced_world_deferrals, 0)
        self.assertFalse(any(row[0] == Op.RUN for row in writer.messages))
        await calendar.close()

    async def test_blocked_native_timer_grants_without_per_timer_settlement(self):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        host[0] = 2_100_000_000
        wait(calendar, peer, 1_500_000_000, flags=5)
        await calendar._drive_task
        self.assertEqual(cuts, [])
        self.assertEqual(
            [row[2] for row in writer.messages if row[0] == Op.RUN],
            [1_500_000_000],
        )
        self.assertEqual(
            calendar.diagnostics()["last_drive_decision"]["reason"],
            "PACED_WORLD_DEFERRED",
        )
        await calendar.close()

    async def test_live_world_owner_does_not_materialize_each_subsecond_timer(self):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        wait(calendar, peer, 1)
        await calendar._drive_task
        calendar.handle(peer, Op.ACK, writer.messages[-1][1], 0)
        host[0] = 3_000_000_000
        async with calendar.operation("product:active-request"):
            for deadline in (
                100_000_000,
                200_000_000,
                900_000_000,
                1_000_000_000,
                1_100_000_000,
            ):
                wait(calendar, peer, deadline)
                await calendar._drive_task
                run = next(row for row in reversed(writer.messages) if row[0] == Op.RUN)
                self.assertEqual(run[2], deadline)
                calendar.handle(peer, Op.ACK, run[1], 0)
            self.assertEqual(cuts, [100_000_000, 1_000_000_000])
            self.assertEqual(calendar.grants, 6)
            self.assertIsNone(calendar._failure)
        await calendar.close()

    async def test_internal_bootstrap_operation_does_not_require_world_materialization(
        self,
    ):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        release = asyncio.Event()
        entered = asyncio.Event()

        async def hold_bootstrap():
            async with calendar.operation("native-guest:bootstrap", fresh_world=False):
                entered.set()
                await release.wait()

        operation = asyncio.create_task(hold_bootstrap())
        await asyncio.wait_for(entered.wait(), timeout=1)
        host[0] = 2_100_000_000
        wait(calendar, peer, 1_500_000_000, flags=5)
        await calendar._drive_task
        self.assertEqual(cuts, [])
        self.assertEqual(calendar.world_settlements, 0)
        self.assertEqual(
            [row[2] for row in writer.messages if row[0] == Op.RUN],
            [1_500_000_000],
        )
        self.assertEqual(
            calendar.diagnostics()["last_drive_decision"]["reason"],
            "PACED_WORLD_DEFERRED",
        )
        release.set()
        await operation
        await calendar.close()

    async def test_paced_idle_does_not_materialize_each_world_second(self):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        deadline = 10_000_000_000_000
        host[0] = deadline + 1_000_000_000
        wait(calendar, peer, deadline, flags=5)
        await calendar._drive_task
        self.assertEqual(cuts, [])
        self.assertEqual(calendar.world_settlements, 0)
        self.assertEqual(calendar.paced_world_deferrals, 10_000)
        self.assertEqual(
            [row[2] for row in writer.messages if row[0] == Op.RUN],
            [deadline],
        )
        await calendar.close()

    async def test_day_sleep_heartbeat_and_split_wait_keep_business_event_order(self):
        second = 1_000_000_000

        async def replay(sleep_ends, flags):
            host = [0]
            events = [3600, 43_200, 86_399]
            ledger, cuts = [], []

            async def state():
                return events[0] * second if events else None

            async def settle(cut, minimum):
                self.assertLessEqual(minimum, cut)
                cuts.append(cut)
                if events and events[0] * second <= cut:
                    self.assertEqual(events[0] * second, cut)
                    ledger.append(("business", events.pop(0)))
                return cut

            calendar = Calendar(
                0,
                settle,
                state,
                participant_roles={1: "kernel"},
                host_monotonic_ns=lambda: host[0],
                world_resolution_ns=second,
            )
            peer, writer = connect(calendar)
            writer.flags = flags
            host[0] = 86_400 * second
            heartbeats = set(range(60, 86_401, 60))
            try:
                # A native kernel exposes the earliest task timer: the long
                # foreground sleep, background heartbeat, or a split sleep.
                for deadline in sorted(heartbeats | set(sleep_ends)):
                    wait(calendar, peer, deadline * second, flags=flags)
                    await calendar._drive_task
                    self.assertIsNone(calendar._failure)
                    run = next(
                        row for row in reversed(writer.messages) if row[0] == Op.RUN
                    )
                    self.assertEqual(run[2], deadline * second)
                    calendar.handle(peer, Op.ACK, run[1], 0)
                    if deadline in heartbeats:
                        async with calendar.operation(
                            "heartbeat-output:" + str(deadline),
                            atomic=True,
                            fresh_world=False,
                        ):
                            ledger.append(("heartbeat", deadline))
                self.assertEqual(calendar.now_ns, 86_400 * second)
                self.assertEqual(
                    cuts, [3600 * second, 43_200 * second, 86_399 * second]
                )
                self.assertEqual(calendar.world_settlements, 3)
                self.assertEqual(calendar.grants, len(heartbeats | set(sleep_ends)))
                return ledger
            finally:
                await calendar.close()

        results = []
        for flags in (1, 5):
            with self.subTest(flags=flags):
                one_sleep = await replay([86_400], flags)
                split_sleep = await replay([20_000, 40_000, 60_000, 86_400], flags)
                self.assertEqual(one_sleep, split_sleep)
                self.assertEqual(
                    sum(kind == "heartbeat" for kind, _ in one_sleep), 1440
                )
                self.assertLess(
                    one_sleep.index(("business", 3600)),
                    one_sleep.index(("heartbeat", 3600)),
                )
                results.append(one_sleep)
        self.assertEqual(results[0], results[1])

    async def test_lazy_world_catches_up_before_host_operation(self):
        host = [0]
        cuts = []
        minimums = []

        async def settle(cut, minimum):
            cuts.append(cut)
            minimums.append(minimum)
            return cut

        async def state():
            return None

        calendar = Calendar(
            0,
            settle,
            state,
            participant_roles={1: "kernel"},
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        host[0] = 3_200_000_000
        wait(calendar, peer, 100_000_000_000, flags=5)
        async with asyncio.timeout(2):
            while calendar.now_ns < 3_000_000_000:
                await asyncio.sleep(0.001)
        self.assertEqual(cuts, [])

        host[0] = 4_200_000_000
        entered = asyncio.Event()
        observed = []

        async def host_operation():
            async with calendar.operation("host:lazy-world-query"):
                observed.append(calendar.now_ns)
                entered.set()

        task = asyncio.create_task(host_operation())
        await asyncio.wait_for(entered.wait(), timeout=2)
        await task
        async with asyncio.timeout(2):
            while calendar._world_refresh_pending or calendar._settling:
                await asyncio.sleep(0)
        # Ingress belongs to the already admitted native instant, even when
        # another host second has elapsed while the World was lazy.
        self.assertEqual(observed, [3_000_000_000])
        self.assertEqual(cuts, [3_000_000_000, 3_000_000_000])
        self.assertEqual(minimums, [0, 3_000_000_000])
        self.assertEqual(calendar.world_settlements, 2)
        self.assertEqual(
            calendar.diagnostics()["drive_decisions"]["HOST_OPERATION_SETTLED"], 2
        )
        await calendar.close()

    async def test_idle_sentinel_is_not_a_centuries_long_timer(self):
        cuts = []
        calendar = clock(cuts.append)
        peer, writer = connect(calendar)
        wait(calendar, peer, NO_EVENT)
        await asyncio.sleep(0.01)
        self.assertFalse(cuts)
        self.assertFalse(any(row[0] == Op.RUN for row in writer.messages))
        await calendar.close()

    async def test_passive_guest_world_event_does_not_invent_guest_wakeup(self):
        cuts = []
        calendar = clock(cuts.append, lambda: 180 if not cuts else None)
        peer, writer = connect(calendar)
        wait(calendar, peer, NO_EVENT)
        async with asyncio.timeout(2):
            while not cuts:
                await asyncio.sleep(0.001)
        self.assertEqual(cuts, [180])
        self.assertFalse(any(row[0] == Op.RUN for row in writer.messages))
        await calendar.close()

    async def test_io_registration_is_atomic_even_against_paced_ticks(self):
        cuts = []
        calendar = clock(cuts.append)
        peer, _ = connect(calendar)
        async with calendar.operation(
            "device:readiness-registration", atomic=True, fresh_world=False
        ):
            wait(calendar, peer, 100)
            await asyncio.sleep(0.01)
            self.assertFalse(cuts)
        await calendar._drive_task
        self.assertEqual(cuts, [])
        self.assertEqual([m[2] for m in peer.writer.messages if m[0] == Op.RUN], [100])
        await calendar.close()

    async def test_parked_atomic_ingress_materializes_only_the_current_cut(self):
        host = [0]
        cuts = []
        calendar = clock(
            cuts.append,
            host_monotonic_ns=lambda: host[0],
            world_resolution_ns=1_000_000_000,
        )
        peer, writer = connect(calendar)
        writer.flags = 5
        host[0] = 3_200_000_000
        wait(calendar, peer, 100_000_000_000, flags=5)
        async with asyncio.timeout(2):
            while calendar.now_ns < 3_000_000_000:
                await asyncio.sleep(0)
        self.assertEqual(cuts, [])

        with tempfile.TemporaryDirectory(prefix="lw-parked-ingress-") as temporary:
            server = ControlServer(
                calendar,
                Path(temporary) / "private" / "control.sock",
                owner_uid=os.getuid(),
            )
            await server.start()
            client = await ClockClient.connect(
                server.path, epoch_ns=0, world_resolution_ns=1_000_000_000
            )
            try:
                receipt = await asyncio.wait_for(
                    client.transition("begin_io", "parked:fresh-ingress"), 0.5
                )
                self.assertEqual(receipt.world_time_ns, 3_000_000_000)
                self.assertEqual(cuts, [3_000_000_000])
                host[0] = 5_200_000_000
                calendar._kick()
                await asyncio.sleep(0.01)
                self.assertEqual(calendar.now_ns, receipt.world_time_ns)
                self.assertFalse(any(row[0] == Op.RUN for row in writer.messages))
                await client.transition("finish", "parked:fresh-ingress")
                self.assertIsNone(calendar._failure)
            finally:
                await server.close()
                await client.close()

    async def test_rpc_upper_bound_is_not_exposed_before_actual_world_events(self):
        entered, release = asyncio.Event(), asyncio.Event()
        cuts = []

        events = [180_000_000_000, 360_000_000_000, 600_000_000_000]

        async def state():
            # A first settlement can discover a nearer event while validating
            # the cached upper bound. No native RUN may expose that bound.
            return (600_000_000_000 if not cuts else events[0]) if events else None

        async def settle(ceiling, minimum):
            if not cuts:
                entered.set()
                await release.wait()
            actual = min(ceiling, events[0]) if events else ceiling
            if events and actual == events[0]:
                events.pop(0)
            self.assertGreaterEqual(actual, minimum)
            cuts.append(actual)
            return actual

        calendar = Calendar(0, settle, state, participant_roles={1: "kernel"})
        peer, writer = connect(calendar)
        wait(calendar, peer, 600_000_000_000)
        await entered.wait()
        calendar.handle(peer, Op.GET, 77, 0)
        self.assertEqual(calendar.now_ns, 0)
        self.assertFalse(
            any(row[0] == Op.ACK and row[1] == 77 for row in writer.messages)
        )
        operation = calendar.operation("native:arrived-during-world-rpc")
        observed = []

        async def host_work():
            async with operation:
                observed.append((calendar.now_ns, operation.admitted_at_ns))

        host = asyncio.create_task(host_work())
        release.set()
        await host
        await calendar._drive_task
        self.assertEqual(
            cuts, [180_000_000_000, 180_000_000_000, 360_000_000_000, 600_000_000_000]
        )
        self.assertEqual(observed, [(180_000_000_000, 180_000_000_000)])
        self.assertEqual(
            [row[2] for row in writer.messages if row[0] == Op.RUN], [600_000_000_000]
        )
        self.assertIn((Op.ACK, 77, 180_000_000_000), writer.messages)
        await calendar.close()

    async def test_native_change_during_world_state_read_invalidates_candidate(self):
        entered, release = asyncio.Event(), asyncio.Event()
        reads = 0
        cuts = []

        async def state():
            nonlocal reads
            reads += 1
            if reads == 1:
                entered.set()
                await release.wait()
            return 100 if not cuts else None

        async def settle(ceiling, minimum):
            cuts.append(ceiling)
            return ceiling

        calendar = Calendar(0, settle, state, participant_roles={1: "kernel"})
        peer, _ = connect(calendar)
        wait(calendar, peer, 600)
        await entered.wait()
        calendar.handle(peer, Op.REQUEST, 55, 100)
        release.set()
        await calendar._drive_task
        self.assertGreaterEqual(reads, 2)
        self.assertEqual(cuts, [100])
        await calendar.close()

    async def test_cancelled_parked_host_body_leaves_no_active_owner(self):
        entered, release = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def settle(_):
            loop.call_soon_threadsafe(entered.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=2)

        calendar = clock(
            settle, lambda: 600_000_000_000 if not entered.is_set() else None
        )
        peer, _ = connect(calendar)
        wait(calendar, peer, 600_000_000_000)
        await entered.wait()
        operation = calendar.operation("native:cancelled-before-admission")
        ran = False

        async def body():
            nonlocal ran
            async with operation:
                ran = True

        task = asyncio.create_task(body())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        release.set()
        await calendar._drive_task
        self.assertFalse(ran)
        self.assertNotIn(
            "host:" + operation.identity, calendar._authority.inspect()[1].blocked_by
        )
        await calendar.close()

    async def test_unchanged_world_cut_still_runs_every_native_timer(self):
        cuts = []
        calendar = clock(cuts.append, world_resolution_ns=100)
        peer, writer = connect(calendar)
        for deadline in (10, 20, 99, 100, 101):
            wait(calendar, peer, deadline)
            await calendar._drive_task
            run = writer.messages[-1]
            self.assertEqual(run[0], Op.RUN)
            self.assertEqual(run[2], deadline)
            calendar.handle(peer, Op.ACK, run[1], 0)
        self.assertEqual(cuts, [])
        self.assertEqual(calendar.grants, 5)
        self.assertEqual(calendar.discrete_world_deferrals, 5)
        await calendar.close()

    async def test_world_event_in_current_resolution_is_never_skipped(self):
        cuts = []
        calendar = clock(
            cuts.append, lambda: 20 if not cuts else None, world_resolution_ns=100
        )
        peer, writer = connect(calendar)
        wait(calendar, peer, 10)
        await calendar._drive_task
        calendar.handle(peer, Op.ACK, writer.messages[-1][1], 0)
        wait(calendar, peer, 30)
        await calendar._drive_task
        self.assertEqual(cuts, [20])
        self.assertEqual(
            [row[2] for row in writer.messages if row[0] == Op.RUN], [10, 30]
        )
        await calendar.close()

    async def test_discrete_lazy_cut_fails_closed_if_world_returns_a_missed_event(self):
        async def state():
            return 10_000_000_000

        async def settle(ceiling, minimum):
            # An unowned mutation violates the cached boundary contract. It
            # must stop the runtime, never rewind guest time or grant past it.
            return 5_000_000_000

        calendar = Calendar(0, settle, state, participant_roles={1: "kernel"})
        peer, writer = connect(calendar)
        wait(calendar, peer, 6_000_000_000)
        await calendar._drive_task
        calendar.handle(peer, Op.ACK, writer.messages[-1][1], 0)
        wait(calendar, peer, 12_000_000_000)
        await calendar._drive_task
        self.assertIsInstance(calendar._failure, ValueError)
        self.assertEqual(calendar.now_ns, 6_000_000_000)
        self.assertEqual(
            [m[2] for m in writer.messages if m[0] == Op.RUN], [6_000_000_000]
        )
        self.assertTrue(writer.closed)
        await calendar.close()

    async def test_new_deadline_during_run_drain_is_not_lost(self):
        cuts = []
        calendar = clock(cuts.append)
        peer, writer = connect(calendar)

        async def next_request():
            await asyncio.sleep(0)
            run = next(item for item in writer.messages if item[0] == Op.RUN)
            calendar.handle(peer, Op.ACK, run[1], 0)
            wait(calendar, peer, 200)

        writer.on_run = next_request
        wait(calendar, peer, 100)
        await calendar._drive_task
        self.assertEqual(cuts, [])
        self.assertEqual([m[2] for m in writer.messages if m[0] == Op.RUN], [100, 200])
        self.assertEqual(calendar.barriers, 0)
        self.assertIsNone(calendar._failure)
        await calendar.close()

    async def test_world_commit_parks_new_host_operation_before_its_body(self):
        cuts = []
        host = [0]
        entered, release, ran = asyncio.Event(), asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def settle(cut):
            cuts.append(cut)
            if len(cuts) == 1:
                loop.call_soon_threadsafe(entered.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=2)

        calendar = clock(
            settle,
            lambda: 100_000_000_000 if not cuts else None,
            host_monotonic_ns=lambda: host[0],
        )
        peer, writer = connect(calendar)
        wait(calendar, peer, 200_000_000_000)
        await asyncio.wait_for(entered.wait(), 2)
        operation = calendar.operation("sdk:actual-control-request")

        async def host_body():
            async with operation:
                self.assertEqual(calendar.now_ns, 100_000_000_000)
                ran.set()

        task = asyncio.create_task(host_body())
        await asyncio.sleep(0)
        self.assertFalse(ran.is_set())
        self.assertFalse(any(m[0] == Op.RUN for m in writer.messages))
        # A slow World commit must admit its queued consumer at the committed
        # cut before catching up the host time consumed by that commit.
        host[0] = 5_000_000_000
        release.set()
        await task
        await calendar._drive_task
        self.assertTrue(ran.is_set())
        self.assertEqual(cuts, [100_000_000_000, 100_000_000_000])
        await calendar.close()

    async def test_external_wait_is_paced_by_host_clock_not_timer_presence(self):
        cuts = []
        calendar = clock(cuts.append)
        peer, writer = connect(calendar)
        writer.flags = 3
        wait(calendar, peer, 600_000_000_000, flags=3)
        await asyncio.sleep(0.01)
        self.assertFalse(cuts)
        # The actual native wake/return supplies a new safe WAIT; no inference
        # from packets, open descriptors or elapsed quiet time clears it.
        peer.wait_flags = 1
        writer.flags = 1
        calendar._publish()
        calendar._kick()
        await calendar._drive_task
        self.assertEqual(cuts, [])
        self.assertEqual(
            [m[2] for m in writer.messages if m[0] == Op.RUN], [600_000_000_000]
        )
        await calendar.close()

    async def test_world_boundary_requires_new_native_barrier_before_jump(self):
        cuts = []
        calendar = clock(cuts.append, lambda: 180_000_000_000 if not cuts else None)
        peer, writer = connect(calendar)
        writer.flags = 3  # New external wake source registered during settlement.
        wait(calendar, peer, 600_000_000_000)
        await asyncio.sleep(0.02)
        self.assertEqual(cuts, [180_000_000_000])
        self.assertFalse(any(m[0] == Op.RUN for m in writer.messages))
        await calendar.close()

    async def test_deadline_registration_without_wait_cannot_advance(self):
        cuts = []
        calendar = clock(cuts.append)
        peer, _ = connect(calendar)
        calendar.handle(peer, Op.REQUEST, 2, 600_000_000_000)
        await calendar._drive_task
        self.assertFalse(cuts)
        await calendar.close()

    async def test_obsolete_wait_contract_fails_closed(self):
        calendar = clock(lambda _: None)
        peer, _ = connect(calendar)
        with self.assertRaisesRegex(RuntimeError, "wait-source contract"):
            wait(calendar, peer, 600, flags=(1 << 64) - 1)
        await calendar.close()

    async def test_settlement_failure_never_grants_guest_or_new_host_work(self):
        def settle(_):
            raise RuntimeError("world persistence unavailable")

        calendar = clock(settle, lambda: 100)
        peer, writer = connect(calendar)
        wait(calendar, peer, 100)
        await calendar._drive_task
        self.assertIsInstance(calendar._failure, RuntimeError)
        self.assertTrue(writer.closed)
        self.assertFalse(any(m[0] == Op.RUN for m in writer.messages))
        evidence = calendar.diagnostics()
        self.assertEqual(evidence["authority"]["status"], "unavailable")
        self.assertIn("time authority is stopped", evidence["authority"]["error"])
        with self.assertRaises(RuntimeError):
            calendar.operation("sdk:later")
        await calendar.close()


if __name__ == "__main__":
    unittest.main()
