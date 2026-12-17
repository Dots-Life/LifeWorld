from contextlib import asynccontextmanager
import asyncio
import base64
import json
from pathlib import Path
import signal
import tempfile
import unittest

import pytest

from lifeworld.time_runtime.channel import DeviceOutput, Kind, Receipt
from lifeworld.time_runtime.process import ProcessService


class Clock:
    def __init__(self):
        self.active = set()
        self.operations = []
        self.epoch_ns = 1_790_000_000_000_000_000
        self.world_resolution_ns = 1_000_000_000
        self.finalization_ns = self.epoch_ns

    async def transition(self, operation, identity):
        if operation != "begin_io":
            raise ValueError("unexpected test transition")
        self.active.add(identity)
        return Receipt(self.finalization_ns, identity)

    @asynccontextmanager
    async def operation(self, identity, **kwargs):
        self.active.add(identity)
        self.operations.append((identity, kwargs))
        try:
            yield
        finally:
            self.active.remove(identity)


class Device:
    def __init__(self):
        self.clock = Clock()
        self.outputs = asyncio.Queue()
        self.sequence = 0
        self.returned = []
        self.requests = []
        self.reply = True
        self.early_exit = False
        self.timestamp = 1_790_000_000_000_000_000

    def emit(self, value):
        if value.get("kind") == "exit" and "snapshot" not in value:
            primary = any(
                request["id"] == value["process"]
                and request["method"] == "spawn"
                and request["params"]["episode_primary"]
                for request in self.requests
            )
            value["snapshot"] = (
                {
                    key: self.timestamp
                    for key in (
                        "observed_exit_ns",
                        "users_frozen_ns",
                        "filesystem_frozen_ns",
                    )
                }
                if primary
                else None
            )
        self.sequence += 1
        self.outputs.put_nowait(
            DeviceOutput(
                Kind.OUTPUT,
                json.dumps(value).encode() + b"\n",
                self.sequence,
                self.timestamp,
            )
        )
        return self.sequence

    async def send(self, data, **_kwargs):
        request = json.loads(data)
        self.requests.append(request)
        if self.early_exit and request["method"] == "spawn":
            self.emit({"kind": "exit", "process": request["id"], "returncode": 1})
        if self.reply:
            self.respond(request)
        return Receipt(self.timestamp, "input")

    def respond(self, request):
        method = request["method"]
        self.emit(
            {
                "kind": "reply",
                "id": request["id"],
                "ok": True,
                "result": {"process": request["id"], "pid": 25}
                if method == "spawn"
                else {"written": 4},
            }
        )

    async def receive(self):
        return await self.outputs.get()

    async def acknowledge(self, receipt):
        if receipt in self.returned:
            raise ValueError("duplicate return")
        self.returned.append(receipt)


class NativeProcessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device = Device()
        self.service = ProcessService(self.device)
        self.device.emit(
            {"kind": "ready", "uid": 1000, "gid": 1000, "home": "/home/user"}
        )
        await self.service.ready

    async def asyncTearDown(self):
        for process in self.service.processes.values():
            if not process.exit.done():
                self.device.emit(
                    {"kind": "exit", "process": process.identity, "returncode": 0}
                )
                await process.exit
        await self.service.close()

    async def open(self, **kwargs):
        return await self.service.open(
            argv=["true"], env={}, cwd="/home/user", process_user="user", **kwargs
        )

    async def test_bootstrap_process_rpc_stays_inside_the_uncommitted_cut(self):
        process = await self.open(unrestricted_work=True, fresh_world=False)

        self.assertFalse(process.fresh_world)
        before_close = list(self.device.clock.operations)
        self.assertTrue(before_close)
        self.assertTrue(
            all(
                kwargs.get("fresh_world") is False
                for identity, kwargs in before_close
                if identity.startswith(
                    ("process-rpc:", "process-reply:", "native-input:", "process-route:")
                )
            )
        )

    async def test_primary_process_uses_fresh_world_for_later_input(self):
        process = await self.open(episode_primary=True, fresh_world=False)

        self.assertTrue(process.fresh_world)
        spawn = next(
            kwargs
            for identity, kwargs in self.device.clock.operations
            if identity.startswith("process-rpc:")
        )
        self.assertIs(spawn["fresh_world"], False)

    async def test_stdout_receipt_is_retained_and_lines_use_last_chunk_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = await self.open(log_dir=Path(temporary) / "stream")
            first = self.device.emit(
                {
                    "kind": "stdout",
                    "process": process.identity,
                    "data": base64.b64encode(b'{"value":').decode(),
                }
            )
            chunk = await process.receive()
            self.assertEqual(chunk.receipt, first)
            self.assertNotIn(first, self.device.returned)
            await process.acknowledge(first)
            with self.assertRaises(ValueError):
                await process.acknowledge(first)
            self.device.timestamp += 240_000_000_000
            last = self.device.emit(
                {
                    "kind": "stdout",
                    "process": process.identity,
                    "data": base64.b64encode(b"123}\n").decode(),
                }
            )
            await process.receive()
            await process.acknowledge(last)
            row = json.loads((process.log_dir / "stdout.timing.jsonl").read_text())
            self.assertEqual(row["world_time"], "2026-09-21T14:17:20.000000000+00:00")
            self.assertIn(str(last), row["source_id"])
            self.assertEqual(
                (process.log_dir / "stdout.jsonl").read_bytes(), b'{"value":123}\n'
            )

    async def test_cancellation_cannot_abandon_guest_owned_input(self):
        process = await self.open()
        self.device.reply = False
        sending = asyncio.create_task(process.send(b"1234"))
        while len(self.device.requests) < 2:
            await asyncio.sleep(0)
        request = self.device.requests[-1]
        sending.cancel()
        await asyncio.sleep(0)
        self.assertFalse(sending.done())
        self.assertNotIn("process-rpc:" + request["id"], self.device.clock.active)
        self.assertIn(request["id"], self.service.pending)
        self.device.respond(request)
        with self.assertRaises(asyncio.CancelledError):
            await sending
        self.assertNotIn("process-rpc:" + request["id"], self.device.clock.active)
        self.assertFalse(self.service.pending)

    async def test_exit_receipt_is_independent_of_descendant_held_stdout(self):
        process = await self.open()
        receipt = self.device.emit(
            {"kind": "exit", "process": process.identity, "returncode": 7}
        )
        await process.exit
        closed = await process.close()
        self.assertEqual(closed.returncode, 7)
        self.assertEqual(closed.receipt, receipt)
        self.assertEqual(closed.world_time_ns, self.device.timestamp)
        self.assertFalse(process.eof)

    async def test_output_ownership_is_bounded_private_metadata_without_side_effects(self):
        process = await self.open()
        process.receipts.update(range(100, 170))
        process.returncode = 0
        process.eof.add("stderr")
        operations_before = list(self.device.clock.operations)
        returned_before = list(self.device.returned)
        result = self.service.output_ownership()
        self.assertEqual(result["total_receipts"], 70)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["owners"]), 64)
        self.assertEqual(
            result["owners"][0],
            {
                "receipt": 100,
                "process_id": process.identity,
                "log_id": None,
                "pid": 25,
                "closed": False,
                "exited": True,
                "eof": ["stderr"],
            },
        )
        self.assertEqual(len(process.receipts), 70)
        self.assertEqual(self.device.clock.operations, operations_before)
        self.assertEqual(self.device.returned, returned_before)

    async def test_helper_close_does_not_wait_for_a_new_actor_world_cut(self):
        process = await self.open()
        original = self.device.clock.operation
        @asynccontextmanager
        async def no_new_business_cut(identity, **kwargs):
            if kwargs.get("fresh_world", True):
                raise AssertionError("retirement attempted a new Actor/World admission")
            async with original(identity, **kwargs):
                yield
        self.device.clock.operation = no_new_business_cut
        closing = asyncio.create_task(process.close(force=True))
        while len(self.device.requests) < 2:
            await asyncio.sleep(0)
        self.device.emit({"kind": "exit", "process": process.identity, "returncode": -9})
        result = await asyncio.wait_for(closing, 1)
        self.assertEqual(result.returncode, -9)
        self.assertTrue(process.closed)

    async def test_force_close_kills_first_and_retains_output_and_primary_snapshot(
        self,
    ):
        process = await self.open(episode_primary=True)
        receipt = self.device.emit(
            {
                "kind": "stdout",
                "process": process.identity,
                "data": base64.b64encode(b"final\n").decode(),
            }
        )
        await process.receive()
        closing = asyncio.create_task(process.close(force=True))
        while len(self.device.requests) < 2:
            await asyncio.sleep(0)
        self.assertEqual(self.device.requests[-1]["method"], "signal")
        self.assertEqual(self.device.requests[-1]["params"]["signal"], signal.SIGKILL)
        self.assertFalse(closing.done())
        closing.cancel()
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        self.device.emit(
            {"kind": "exit", "process": process.identity, "returncode": -signal.SIGKILL}
        )
        with self.assertRaises(asyncio.CancelledError):
            await closing
        self.assertIn(receipt, self.device.returned)
        self.assertTrue(process.closed)
        self.assertIsNotNone(self.service.snapshot)
        self.assertEqual(process.exit.result().returncode, -signal.SIGKILL)

    async def test_primary_force_exit_before_signal_reply_keeps_its_exit_receipt(self):
        process = await self.open(episode_primary=True)
        self.device.reply = False
        closing = asyncio.create_task(process.close(force=True))
        while len(self.device.requests) < 2:
            await asyncio.sleep(0)
        request = self.device.requests[-1]
        self.device.timestamp += 10
        self.device.clock.finalization_ns = self.device.timestamp
        self.device.emit(
            {
                "kind": "exit",
                "process": process.identity,
                "returncode": -signal.SIGKILL,
                "snapshot": {
                    "users_frozen_ns": self.device.timestamp - 3,
                    "observed_exit_ns": self.device.timestamp - 2,
                    "filesystem_frozen_ns": self.device.timestamp - 1,
                },
            }
        )
        result = await asyncio.wait_for(closing, 1)
        self.assertEqual(result.returncode, -signal.SIGKILL)
        self.assertIsNotNone(result.finalization_world_time_ns)
        self.device.respond(request)
        await asyncio.sleep(0)
        self.assertIsNone(self.service.failure)

    async def test_normal_close_uses_term_without_freezing_another_session(self):
        process = await self.open()
        closing = asyncio.create_task(process.close())
        while len(self.device.requests) < 2:
            await asyncio.sleep(0)
        self.assertEqual(self.device.requests[-1]["params"]["signal"], signal.SIGTERM)
        self.device.emit({"kind": "exit", "process": process.identity, "returncode": 0})
        self.assertIsNone((await closing).finalization_world_time_ns)
        self.assertFalse(self.service.terminal)

    async def test_root_process_is_rejected_before_spawn(self):
        with self.assertRaises(ValueError):
            await self.service.open(argv=["true"], env={}, cwd="/", process_user="root")
        self.assertFalse(self.device.requests)

    async def test_controller_only_work_is_forwarded_to_guest_spawn(self):
        await self.open(unrestricted_work=True)
        spawn = next(
            request for request in self.device.requests if request["method"] == "spawn"
        )
        self.assertIs(spawn["params"]["unrestricted_work"], True)

        with self.assertRaisesRegex(ValueError, "explicit boolean"):
            await self.open(unrestricted_work=1)

    async def test_primary_process_cannot_enter_controller_work(self):
        await self.open(episode_primary=True, unrestricted_work=True)
        spawn = next(
            request for request in self.device.requests if request["method"] == "spawn"
        )
        self.assertIs(spawn["params"]["episode_primary"], True)
        self.assertIs(spawn["params"]["unrestricted_work"], False)

    async def test_primary_exit_before_spawn_reply_keeps_terminal_time_frozen(self):
        self.device.early_exit = True
        process = await self.open(episode_primary=True)
        exited = await process.wait_exit()
        self.assertEqual(exited.returncode, 1)
        self.assertEqual(exited.finalization_world_time_ns, self.device.timestamp)
        self.assertIn(
            "episode-finalization:" + process.identity, self.device.clock.active
        )
        with self.assertRaises(RuntimeError):
            await self.open(episode_primary=True)
        requests = len(self.device.requests)
        with self.assertRaisesRegex(RuntimeError, "episode ended"):
            await self.open()
        self.assertEqual(len(self.device.requests), requests)

    async def test_primary_freeze_ends_other_receivers_and_pending_rpc(self):
        from lifeworld.time_runtime.process import EpisodeEndedError

        primary = await self.open(episode_primary=True)
        other = await self.open()
        receiving = asyncio.create_task(other.receive())
        waiting = asyncio.create_task(other.wait_exit())
        self.device.reply = False
        sending = asyncio.create_task(other.send(b"data"))
        while len(self.device.requests) < 3:
            await asyncio.sleep(0)
        request = self.device.requests[-1]
        self.device.emit({"kind": "exit", "process": primary.identity, "returncode": 0})
        await primary.wait_exit()
        for task in (receiving, waiting, sending):
            with self.assertRaises(EpisodeEndedError):
                await asyncio.wait_for(task, 1)
        self.assertFalse(other.exit.done())
        with self.assertRaises(EpisodeEndedError):
            await other.close()
        self.device.respond(request)
        await asyncio.sleep(0)
        self.assertIsNone(self.service.failure)

    async def test_finalization_keeps_actual_cut_when_admission_crosses_a_second(self):
        primary = await self.open(episode_primary=True)
        self.device.timestamp += 999_999_995
        self.device.clock.finalization_ns = self.device.timestamp + 20
        self.device.emit({"kind": "exit", "process": primary.identity, "returncode": 0})
        exited = await primary.wait_exit()
        self.assertEqual(exited.world_time_ns, self.device.timestamp)
        self.assertEqual(exited.finalization_world_time_ns, self.device.timestamp + 20)
        self.assertEqual(
            self.service.snapshot["finalization_world_time_ns"],
            self.device.timestamp + 20,
        )
        self.assertIsNone(self.service.failure)


@pytest.mark.asyncio
async def test_inspection_retires_terminal_clock_owner_before_guest_command():
    from types import SimpleNamespace
    from lifeworld.time_runtime.process import ProcessService

    service = object.__new__(ProcessService)
    service.terminal = True
    service.inspection = False
    service.snapshot = {"frozen": True}
    service.primary_id = "primary"
    primary = SimpleNamespace(
        identity="primary",
        finalization=object(),
        episode_primary=True,
        receipts={},
        closed=False,
    )
    service.processes = {"primary": primary}
    order = []

    async def transition(operation, identity):
        order.append((operation, identity))

    service.device = SimpleNamespace(clock=SimpleNamespace(transition=transition))

    async def request(method, params):
        assert order == [("finish", "episode-finalization:primary")]
        return {"inspection": True, "previous_work_reaped": True}, None

    service.request = request
    result = await service.begin_inspection()
    assert result["previous_work_reaped"] and service.inspection and primary.closed
