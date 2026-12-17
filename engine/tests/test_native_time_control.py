"""Actual private Unix transport admission and disconnected-owner behavior."""

import asyncio
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from lifeworld.time_runtime.calendar import Calendar
from lifeworld.time_runtime.channel import ClockClient
from lifeworld.time_runtime.control import ControlServer


async def settle(ceiling, minimum):
    return ceiling


async def next_event():
    return None


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="lw-clock-control-test-")
        self.clock = Calendar(0, settle, next_event, participant_roles={1: "kernel"})
        self.server = ControlServer(
            self.clock,
            Path(self.temp.name) / "private" / "control.sock",
            owner_uid=os.getuid(),
        )
        await self.server.start()
        self.reader, self.writer = await asyncio.open_unix_connection(self.server.path)

    async def asyncTearDown(self):
        self.writer.close()
        await self.writer.wait_closed()
        await self.server.close()
        self.temp.cleanup()

    async def request(self, operation, identity, *, fresh_world=True):
        request = {"operation": operation, "identity": identity}
        if operation in {"begin", "begin_io"}:
            request["fresh_world"] = fresh_world
        self.writer.write(json.dumps(request).encode() + b"\n")
        await self.writer.drain()
        return json.loads(await self.reader.readline())

    async def test_native_begin_and_return_are_owned_and_private(self):
        self.assertEqual(stat.S_IMODE(self.server.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.server.path.parent.stat().st_mode), 0o700)
        self.assertEqual(
            await self.request("begin", "sdk-session:tool-request:1"),
            {"ok": True, "at_ns": 0},
        )
        self.assertIn(
            "host:sdk-session:tool-request:1",
            self.clock._authority.inspect()[1].blocked_by,
        )
        self.assertTrue(
            (await self.request("finish", "sdk-session:tool-request:1"))["ok"]
        )
        self.assertNotIn(
            "host:sdk-session:tool-request:1",
            self.clock._authority.inspect()[1].blocked_by,
        )
        self.assertFalse(
            (await self.request("finish", "sdk-session:tool-request:1"))["ok"]
        )

    async def test_bootstrap_admission_stays_outside_world_freshness(self):
        response = await self.request(
            "begin", "bootstrap:controller-probe", fresh_world=False
        )

        self.assertTrue(response["ok"])
        self.assertNotIn("bootstrap:controller-probe", self.clock._world_operations)
        self.assertIn(
            "host:bootstrap:controller-probe",
            self.clock._authority.inspect()[1].blocked_by,
        )
        self.assertTrue(
            (await self.request("finish", "bootstrap:controller-probe"))["ok"]
        )

    async def test_lost_native_owner_cannot_be_dropped_to_permit_time(self):
        await self.request("begin", "bridge:pending-native-reply")
        self.writer.close()
        await self.writer.wait_closed()
        for _ in range(10):
            if self.clock._failure is not None:
                break
            await asyncio.sleep(0)
        self.assertIsNotNone(self.clock._failure)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            self.clock.operation("bridge:next-reply")

    async def test_wrong_host_identity_cannot_admit_work(self):
        await self.server.close()
        self.clock = Calendar(0, settle, next_event, participant_roles={1: "kernel"})
        self.server = ControlServer(
            self.clock,
            Path(self.temp.name) / "other-private" / "control.sock",
            owner_uid=os.getuid() + 1,
        )
        await self.server.start()
        self.writer.close()
        self.reader, self.writer = await asyncio.open_unix_connection(self.server.path)
        response = json.loads(await self.reader.readline())
        self.assertFalse(response["ok"])
        self.assertFalse(self.clock._operations)

    async def test_explicit_native_abort_fails_time_before_client_returns(self):
        await self.request("begin", "sdk:malformed-frame")
        client = await ClockClient.connect(
            self.server.path, epoch_ns=0, world_resolution_ns=1
        )
        await client.abort(ValueError("malformed native frame"))
        self.assertIsNotNone(self.clock._failure)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            self.clock.operation("sdk:must-not-continue")

    async def test_provider_teardown_retires_late_abort_without_new_fault(self):
        await self.request("begin", "native:owned-before-close")
        # NativeGuest revokes admission before it closes child connections.
        self.server._closing = True
        await self.clock.close()
        self.writer.write(b'{"operation":"abort","identity":"native:device-eof"}\n')
        await self.writer.drain()
        self.assertEqual(await self.reader.readline(), b"")
        self.assertIsNone(self.clock._failure)

    async def test_cancelled_rejected_admission_never_sends_finish(self):
        received, release, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
        requests = []

        async def reject(reader, writer):
            try:
                requests.append(json.loads(await reader.readline()))
                received.set()
                await release.wait()
                writer.write(b'{"ok":false,"error":"owner already exists"}\n')
                await writer.drain()
                while line := await reader.readline():
                    requests.append(json.loads(line))
                    writer.write(b'{"ok":true,"at_ns":0}\n')
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                ended.set()

        path = Path(self.temp.name) / "rejected.sock"
        server = await asyncio.start_unix_server(reject, path=path)
        client = await ClockClient.connect(path, epoch_ns=0, world_resolution_ns=1)

        async def work():
            async with client.operation("existing-owner"):
                self.fail("rejected admission must not run its body")

        task = asyncio.create_task(work())
        try:
            await received.wait()
            task.cancel()
            release.set()
            with self.assertRaisesRegex(RuntimeError, "rejected admission"):
                await task
        finally:
            await client.close()
            await ended.wait()
            server.close()
            await server.wait_closed()
        self.assertEqual(
            requests,
            [
                {
                    "operation": "begin",
                    "identity": "existing-owner",
                    "fresh_world": True,
                }
            ],
        )

    async def test_client_shutdown_after_peer_loss_is_idempotent(self):
        client = await ClockClient.connect(
            self.server.path, epoch_ns=0, world_resolution_ns=1
        )
        await client.transition("begin", "accepted-connection")
        await client.transition("finish", "accepted-connection")
        await self.server.close()
        self.assertEqual(await client.reader.read(), b"")
        with self.assertRaises((RuntimeError, ConnectionError)):
            await client.transition("begin", "closed-peer")
        await client.close()
        await client.close()
