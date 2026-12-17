"""Real Calendar/process service with explicit synthetic kernel/device receipts.

This tests transport ownership, not Linux's production of WAIT flags. The
separate NativeProvider probe exercises the actual UML process and desktop.
"""

import asyncio
import base64
import json
import unittest
from types import SimpleNamespace

from harbor.environments.lifeworld.native_execution import execute

from lifeworld.time_runtime.calendar import MESSAGE, NO_EVENT, Calendar, Op, Participant
from lifeworld.time_runtime.channel import DeviceOutput, Kind, Receipt
from lifeworld.time_runtime.daemon import RemoteProcess
from lifeworld.time_runtime.process import Chunk, ProcessChannel, ProcessService


class NativeWriter:
    def __init__(self, calendar):
        self.calendar = calendar
        self.flags = 1
        self.messages = []
        self.peer = Participant(self)

    def write(self, data):
        operation, sequence, timestamp = MESSAGE.unpack(data)
        self.messages.append((operation, sequence, timestamp))
        if operation == Op.BROADCAST:
            self.calendar.handle(self.peer, Op.ACK, sequence, self.flags)

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


class NativeClock:
    epoch_ns = 0
    world_resolution_ns = 1

    def __init__(self, calendar):
        self.calendar = calendar
        self.operations = {}

    def operation(self, identity, **kwargs):
        return self.calendar.operation(identity, **kwargs)

    async def abort(self, error):
        self.calendar.fail(error)

    async def transition(self, action, identity, **kwargs):
        if action == "begin":
            owner = self.calendar.operation(identity, **kwargs)
            await owner.__aenter__()
            self.operations[identity] = owner
        else:
            await self.operations.pop(identity).__aexit__(None, None, None)
        return Receipt(self.calendar.now_ns, identity)


class NativeDevice:
    def __init__(self, calendar):
        self.clock = NativeClock(calendar)
        self.calendar = calendar
        self.outputs = asyncio.Queue()
        self.sequence = 0
        self.output_owners = {}
        self.entered = asyncio.Event()
        self.queued = asyncio.Event()
        self.allow_input = asyncio.Event()
        self.allow_return = asyncio.Event()
        self.allow_return.set()
        self.returning = asyncio.Event()
        self.requests = []

    async def send(self, data, *, fresh_world=True):
        request = json.loads(data)
        self.requests.append(request)
        async with self.clock.operation(
            "fixture-input:" + request["id"], fresh_world=fresh_world
        ):
            self.entered.set()
            await self.allow_input.wait()
            self.queued.set()
            return Receipt(self.calendar.now_ns, request["id"])

    async def emit(self, value):
        self.sequence += 1
        receipt = self.sequence
        owner = self.clock.operation(
            "fixture-device-output:" + str(receipt), fresh_world=False
        )
        await owner.__aenter__()
        self.output_owners[receipt] = owner
        self.outputs.put_nowait(
            DeviceOutput(
                Kind.OUTPUT,
                json.dumps(value).encode() + b"\n",
                receipt,
                self.calendar.now_ns,
            )
        )
        return receipt

    async def receive(self):
        return await self.outputs.get()

    async def acknowledge(self, receipt):
        owner = self.output_owners.pop(receipt)
        await owner.__aexit__(None, None, None)
        # The device has returned its owner; the consumer must already hold
        # its own before it awaits the OUTPUT_RETURNED transport receipt.
        self.returning.set()
        await self.allow_return.wait()


class ProcessTimeHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cuts = []

        async def settle(cut, _minimum):
            self.cuts.append(cut)
            return cut

        async def next_event():
            return None

        self.calendar = Calendar(
            0,
            settle,
            next_event,
            participant_roles={1: "kernel", 2: "device", 3: "device"},
            host_monotonic_ns=lambda: 0,
        )
        self.writers = {}
        for identity in (1, 2, 3):
            writer = NativeWriter(self.calendar)
            self.writers[identity] = writer
            self.calendar._participants.add(writer.peer)
            self.calendar.handle(writer.peer, Op.START, 1, identity)
            if identity != 1:
                self.wait(identity, NO_EVENT)
        self.device = NativeDevice(self.calendar)
        self.service = ProcessService(self.device)
        await self.device.emit(
            {"kind": "ready", "uid": 1000, "gid": 1000, "home": "/home/user"}
        )
        await self.service.ready
        await self.until(lambda: not self.calendar._operations)
        self.device.returning.clear()
        self.tasks = []

    async def asyncTearDown(self):
        self.device.allow_input.set()
        self.device.allow_return.set()
        await self.service.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.calendar.close()

    async def until(self, condition):
        async with asyncio.timeout(2):
            while not condition():
                await asyncio.sleep(0)

    def wait(self, identity, deadline, flags=1):
        writer = self.writers[identity]
        writer.flags = flags
        self.calendar.handle(writer.peer, Op.REQUEST, 2, deadline)
        if not writer.peer.waiting:
            self.calendar.handle(writer.peer, Op.WAIT, 3, flags)

    def park_after_timer(self):
        writer = self.writers[1]
        if not writer.peer.waiting and any(row[0] == Op.RUN for row in writer.messages):
            if "run" in writer.peer.outstanding.values():
                self.acknowledge_run()
            # A real kernel executes the granted timer and reports WAIT again.
            # Lazy World time cannot admit a fresh reply while this fixture
            # falsely leaves the kernel running forever after its last RUN.
            self.wait(1, NO_EVENT)

    async def start_input(self):
        self.park_after_timer()
        task = asyncio.create_task(
            self.service.request("stdin", {"process": "reader", "data": "eA=="})
        )
        self.tasks.append(task)
        await self.until(lambda: self.device.entered.is_set() or task.done())
        if task.done():
            await task
        return task

    async def reply(self, *, ok=True):
        self.park_after_timer()
        return await self.device.emit(
            {
                "kind": "reply",
                "id": self.device.requests[-1]["id"],
                "ok": ok,
                "result" if ok else "error": {"written": 1} if ok else "closed pipe",
            }
        )

    def acknowledge_run(self):
        writer = self.writers[1]
        run = next(row for row in reversed(writer.messages) if row[0] == Op.RUN)
        self.calendar.handle(writer.peer, Op.ACK, run[1], 0)

    async def test_guest_stdin_wait_can_jump_only_after_actual_input_handoff(self):
        task = await self.start_input()
        self.wait(1, 60_000_000_000)
        await asyncio.sleep(0.01)
        self.assertEqual(self.cuts, [])
        self.device.allow_input.set()
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)
        self.assertFalse(task.done())
        self.assertTrue(self.service.pending)
        await self.reply()
        result, receipt = await task
        self.assertEqual(result, {"written": 1})
        self.assertEqual(receipt.world_time_ns, 60_000_000_000)

    async def test_completed_setup_retires_late_eof_before_idle_timer_can_jump(self):
        """Actual service/calendar owners survive exit until the caller closes.

        This deterministically reproduces a setup process whose exit precedes
        stdout EOF, as allowed when its descendants hold the output pipe open.
        It tests native receipt ownership, not production Linux WAIT reporting.
        """
        process = ProcessChannel(
            self.service, "desktop-setup", None, fresh_world=False
        )
        process.log_id = "desktop-setup-log"
        self.service.processes[process.identity] = process
        await self.device.emit(
            {
                "kind": "stdout",
                "process": process.identity,
                "data": base64.b64encode(b"desktop session ready\n").decode(),
            }
        )
        await self.device.emit(
            {
                "kind": "exit",
                "process": process.identity,
                "returncode": 0,
                "snapshot": None,
            }
        )

        async def receive_batch():
            output = await process.receive()
            return SimpleNamespace(
                outputs=(output,),
                lease_id=output.receipt if isinstance(output, Chunk) else None,
            )

        async def open_process(*_args, **_kwargs):
            return process

        # This one-frame fixture retains the actual device receipt until the
        # batch consumer returns it; production uses RemoteProcess batches.
        process.receive_batch = receive_batch
        process.release_batch = process.acknowledge
        late_receipts = []

        async def read_evidence(*_args):
            # The stdout EOF becomes available after execute consumes exit.
            late_receipts.append(
                await self.device.emit(
                    {"kind": "stdout_eof", "process": process.identity}
                )
            )
            await self.until(lambda: late_receipts[0] in process.receipts)
            self.wait(1, 60_000_000_000)
            await asyncio.sleep(0)
            self.assertEqual(self.calendar.now_ns, 0)
            self.assertIn(late_receipts[0], self.device.output_owners)
            return b""

        client = SimpleNamespace(
            clock=self.device.clock,
            open_native_process=open_process,
            read_evidence=read_evidence,
        )
        result = await execute(
            client, "setup", cwd="/home/user", env={}, timeout=1
        )
        self.assertEqual(result.stdout, "desktop session ready\n")
        self.assertTrue(process.closed)
        self.assertFalse(process.receipts)
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)
        self.assertFalse(self.device.output_owners)

    async def test_exited_setup_can_retire_when_new_world_admission_is_unavailable(self):
        process = ProcessChannel(self.service, "completed-setup", None, fresh_world=True)
        self.service.processes[process.identity] = process
        await self.device.emit({
            "kind": "exit", "process": process.identity,
            "returncode": 0, "snapshot": None,
        })
        observed = await process.wait_exit()

        clock = process.clock

        def no_new_admission(*args, **kwargs):
            if kwargs.get("fresh_world", True):
                raise AssertionError("bootstrap cannot admit another business cut")
            return clock.operation(*args, **kwargs)

        process.clock = SimpleNamespace(operation=no_new_admission)
        retired = await asyncio.wait_for(process.close(), 0.2)
        self.assertEqual(retired, observed)
        self.assertTrue(process.closed)
        self.assertFalse(self.device.requests)

    async def test_retired_setup_accepts_delayed_descendant_bytes_and_eof(self):
        """Retirement neither waits for nor kills descendants holding the pipe."""
        process = ProcessChannel(
            self.service, "setup-with-descendant", None, fresh_world=False
        )
        self.service.processes[process.identity] = process
        await self.device.emit(
            {
                "kind": "exit",
                "process": process.identity,
                "returncode": 0,
                "snapshot": None,
            }
        )
        await process.wait_exit()
        await process.close()
        self.assertTrue(process.closed)
        self.assertFalse(process.eof)
        self.assertFalse(self.device.requests)
        await self.device.emit(
            {
                "kind": "stdout",
                "process": process.identity,
                "data": base64.b64encode(b"late background bytes\n").decode(),
            }
        )
        await self.device.emit(
            {"kind": "stdout_eof", "process": process.identity}
        )
        await self.until(lambda: not self.device.output_owners)
        self.assertFalse(process.receipts)
        self.wait(1, 60_000_000_000)
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)

    async def test_output_transfer_keeps_owner_without_materializing_world(self):
        """Arbitrary output bytes do not read World; later business ingress does."""
        self.wait(1, 60_000_000_000)
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)
        self.acknowledge_run()
        self.wait(1, NO_EVENT)
        channel = NativeDevice(self.calendar)
        channel.sequence = 100
        remote = RemoteProcess(channel, "output-only")
        receipt = await channel.emit({"text": "ordinary output, not a heartbeat"})
        # Keep the production transport's owned output handoff but use a raw
        # process chunk; this fixture has no new ProcessService RPC consumer.
        output = await channel.outputs.get()
        channel.outputs.put_nowait(Chunk(output.data, receipt, self.calendar.now_ns))
        batch = await remote.claim_output(0, "batch", 1)
        self.assertEqual(batch["outputs"][0]["world_time_ns"], 60_000_000_000)
        self.assertEqual(self.cuts, [])
        self.assertIn(
            "host:output-batch:batch", self.calendar._authority.inspect()[1].blocked_by
        )
        await remote.release_output("batch")
        await asyncio.sleep(0)
        self.assertEqual(self.cuts, [])
        async with self.calendar.operation("business:read"):
            self.assertEqual(self.cuts, [60_000_000_000])

    async def test_reply_transfers_device_owner_before_ack_for_success_and_error(self):
        for ok in (True, False):
            with self.subTest(ok=ok):
                self.device.entered.clear()
                self.device.allow_input.set()
                task = await self.start_input()
                await self.until(lambda: not self.calendar._operations)
                self.device.allow_return.clear()
                self.device.returning.clear()
                await self.reply(ok=ok)
                await self.device.returning.wait()
                deadline = self.calendar.now_ns + 60_000_000_000
                self.wait(1, deadline)
                cuts_before = list(self.cuts)
                await asyncio.sleep(0.01)
                # Returned input can refresh World at this same instant, but
                # cannot advance past the still-owned reply handoff.
                self.assertTrue(
                    all(
                        cut == self.calendar.now_ns
                        for cut in self.cuts[len(cuts_before) :]
                    )
                )
                blockers = self.calendar._authority.inspect()[1].blocked_by
                self.assertIn(
                    "host:process-reply:" + self.device.requests[-1]["id"], blockers
                )
                self.assertFalse(self.device.output_owners)
                self.device.allow_return.set()
                if ok:
                    await task
                else:
                    with self.assertRaisesRegex(RuntimeError, "closed pipe"):
                        await task
                await self.until(
                    lambda deadline=deadline: self.calendar.now_ns == deadline
                )
                self.acknowledge_run()

    async def test_caller_cancellation_retains_rpc_but_does_not_prevent_guest_timer(
        self,
    ):
        task = await self.start_input()
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.device.allow_input.set()
        self.wait(1, 60_000_000_000)
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)
        self.assertFalse(task.done())
        await self.reply()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.service.pending)
        self.assertFalse(self.device.output_owners)

    async def test_cpu_external_and_unknown_waits_still_block_after_input_handoff(self):
        task = await self.start_input()
        self.device.allow_input.set()
        await self.until(lambda: not self.calendar._operations)
        self.wait(1, 60_000_000_000, flags=0)
        for flags in (0, 3, 5):
            self.writers[1].flags = flags
            await self.calendar._native_barrier()
            await asyncio.sleep(0.01)
            self.assertTrue(all(cut == 0 for cut in self.cuts))
            self.assertFalse(task.done())
        self.writers[1].flags = 1
        await self.calendar._native_barrier()
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)
        await self.reply()
        await task

    async def test_malformed_native_reply_fails_calendar_without_releasing_a_jump(self):
        task = await self.start_input()
        self.device.allow_input.set()
        await self.until(lambda: not self.calendar._operations)
        await self.device.emit(
            {"kind": "reply", "id": self.device.requests[-1]["id"], "ok": True}
        )
        with self.assertRaisesRegex(RuntimeError, "native process service ended"):
            await task
        self.assertIsNotNone(self.calendar._failure)
        with self.assertRaisesRegex(RuntimeError, "native time runtime has failed"):
            self.wait(1, 60_000_000_000)
        self.assertEqual(self.cuts, [])

    async def test_caller_timeout_waits_for_native_result_and_preserves_timer_progress(
        self,
    ):
        task = await self.start_input()
        timed = asyncio.create_task(asyncio.wait_for(task, 0.01))
        self.tasks.append(timed)
        await asyncio.sleep(0.02)
        self.assertFalse(timed.done())
        self.device.allow_input.set()
        self.wait(1, 60_000_000_000)
        await self.until(lambda: self.calendar.now_ns == 60_000_000_000)
        await self.reply()
        with self.assertRaises(TimeoutError):
            await timed
        self.assertFalse(self.service.pending)
        self.assertFalse(self.device.output_owners)


if __name__ == "__main__":
    unittest.main()
