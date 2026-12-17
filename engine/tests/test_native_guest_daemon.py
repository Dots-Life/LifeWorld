"""Real localhost HTTP transport with an explicit native-process fixture."""

import asyncio
import base64
from contextlib import asynccontextmanager
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest

from lifeworld.time_runtime.channel import Receipt
from lifeworld.time_runtime.daemon import NativeGuestDaemon, NativeGuestService
from lifeworld.time_runtime.guest import NativeGuest
from lifeworld.time_runtime.process import Chunk, ExitReceipt


EPOCH = 1_790_000_000_000_000_000


class FixtureClock:
    epoch_ns = EPOCH
    world_resolution_ns = 1_000_000_000

    def __init__(self):
        self.active = set()
        self.events = []

    async def transition(self, operation, identity, **_kwargs):
        self.events.append((operation, identity))
        if operation in {"begin", "begin_io"}:
            if identity in self.active:
                raise RuntimeError("duplicate operation")
            self.active.add(identity)
        else:
            self.active.remove(identity)
        return Receipt(EPOCH + 10, identity)

    @asynccontextmanager
    async def operation(self, identity, **_kwargs):
        yield await self.transition("begin", identity)
        await self.transition("finish", identity)


class FixtureProcess:
    def __init__(self, clock, *, log_dir, episode_primary, pid):
        self.clock = clock
        self.pid = pid
        self.episode_primary = episode_primary
        self.outputs = asyncio.Queue()
        self.returned = []
        self.sent = []
        self.closed = False
        self.force_closed = False
        self.exit = asyncio.get_running_loop().create_future()
        self.log_dir = log_dir
        log_dir.mkdir()
        for name in ("stdout.jsonl", "stdout.timing.jsonl", "stderr.txt"):
            (log_dir / name).write_bytes(b"")

    def output(self, data=b'{"ok":true}\n', receipt=21):
        (self.log_dir / "stdout.jsonl").write_bytes(data)
        self.outputs.put_nowait(Chunk(data, receipt, EPOCH + 20))

    async def send(self, data):
        self.sent.append(data)
        return Receipt(EPOCH + 15, len(self.sent))

    async def end_input(self):
        return Receipt(EPOCH + 16, 16)

    async def receive(self):
        return await self.outputs.get()

    async def acknowledge(self, receipt):
        if receipt in self.returned:
            raise ValueError("duplicate ACK")
        self.returned.append(receipt)

    async def wait_exit(self):
        return await asyncio.shield(self.exit)

    async def close(self, *, force=False):
        self.closed = True
        self.force_closed = force
        if not self.exit.done():
            self.exit.set_result(
                ExitReceipt(
                    EPOCH + 30, 30, 0, EPOCH + 31 if self.episode_primary else None
                )
            )
        return self.exit.result()


class FixtureGuest:
    def __init__(self):
        self.clock = FixtureClock()
        self.calendar = SimpleNamespace(
            now_ns=10,
            fail=self.fail,
            diagnostics=lambda: {"now_ns": 10},
            termination=None,
            require_business_open=lambda: None,
        )
        self.failure = asyncio.get_running_loop().create_future()
        self.closing = False
        self.handoff = {"world_ready_ns": EPOCH}
        self.processes = []
        self.openings = []

    def fail(self, error):
        if not self.failure.done():
            self.failure.set_result(error)

    def process_output_ownership(self):
        return {"owners": [], "total_receipts": 0, "truncated": False}

    async def open_native_process(self, argv, env, cwd, **kwargs):
        self.openings.append({"argv": argv, "env": env, "cwd": cwd, **kwargs})
        process = FixtureProcess(
            self.clock,
            log_dir=kwargs["log_dir"],
            episode_primary=kwargs["episode_primary"],
            pid=len(self.processes) + 10,
        )
        self.processes.append(process)
        return process

    async def complete_bootstrap(self, receipt):
        self.handoff["world_initial_input_ns"] = receipt.world_time_ns

    async def close(self):
        self.closing = True
        for process in self.processes:
            await process.close()


class NativeGuestProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_controller_only_work_reaches_process_service(self):
        calls = []

        async def open_process(**kwargs):
            calls.append(kwargs)
            return "process"

        guest = object.__new__(NativeGuest)
        guest.processes = SimpleNamespace(open=open_process)
        guest.closing = False
        guest._handoff_operation = object()

        result = await guest.open_native_process(
            ["/bin/true"],
            {},
            "/home/user",
            log_dir="/evidence/probe",
            unrestricted_work=True,
        )

        self.assertEqual(result, "process")
        self.assertEqual(
            calls,
            [
                {
                    "argv": ["/bin/true"],
                    "env": {},
                    "cwd": "/home/user",
                    "process_user": None,
                    "log_dir": "/evidence/probe",
                    "episode_primary": False,
                    "unrestricted_work": True,
                    "fresh_world": False,
                }
            ],
        )


class NativeDaemonTests(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_discovery_uses_mounted_snapshot_and_its_owned_cut(self):
        from lifeworld.time_runtime.snapshot import FrozenFilesystem

        root = Path(self.temporary.name) / "mounted-fixture"
        folder = root / "home/user/Documents"
        folder.mkdir(parents=True)
        (folder / "对账.xlsx").write_bytes(b"actual workbook bytes are not returned")
        snapshot = object.__new__(FrozenFilesystem)
        snapshot.root, snapshot.mounted = root, True
        cut = dict(
            observed_exit_ns=10,
            users_frozen_ns=11,
            filesystem_frozen_ns=12,
            receipt_world_time_ns=13,
            receipt=7,
            finalization_world_time_ns=14,
        )
        previous = self.guest.processes
        self.guest.processes = SimpleNamespace(snapshot=cut)
        self.service.snapshot = snapshot
        policy = dict(
            extensions=[".xlsx"],
            max_files=4,
            max_total_bytes=1000,
            max_depth=2,
            max_directories=4,
            max_entries=30,
        )
        try:
            status, body = await self.request(
                "/snapshot/discover", {"path": "/home/user/Documents", "policy": policy}
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["cut"], cut)
            self.assertEqual(body["listing"]["status"], "listed")
            self.assertEqual(
                body["listing"]["files"][0]["path"], "/home/user/Documents/对账.xlsx"
            )
            self.assertNotIn("workbook bytes", str(body))
            status, _ = await self.request(
                "/snapshot/discover",
                {"path": "/home/user/Documents", "policy": policy, "execute": True},
            )
            self.assertEqual(status, 400)
            status, _ = await self.request(
                "/snapshot/discover", {"path": "/etc", "policy": policy}
            )
            self.assertEqual(status, 400)
            status, _ = await self.request(
                "/snapshot/discover",
                {"path": "/home/user/Documents", "policy": policy},
                surface="cua",
            )
            self.assertEqual(status, 404)
        finally:
            self.service.snapshot = None
            self.guest.processes = previous
            snapshot.mounted = False

    async def test_mutation_completed_at_poll_deadline_returns_its_receipt(self):
        from unittest.mock import patch

        calls = []
        original_wait = asyncio.wait_for
        deadline = 0.314159

        async def dispatch(path, params):
            calls.append((path, params))
            return {"receipt": 123}

        async def deadline_boundary(future, timeout):
            if timeout != deadline:
                return await original_wait(future, timeout)
            # The poll timer fired, but dispatch completed before the HTTP
            # handler resumed. This ordering must not turn a receipt into 504.
            await original_wait(future, 5)
            raise TimeoutError

        self.service.dispatch = dispatch
        with patch("lifeworld.time_runtime.daemon.MUTATION_POLL_SECONDS", deadline):
            with patch(
                "lifeworld.time_runtime.daemon.asyncio.wait_for", deadline_boundary
            ):
                status, body = await self.request(
                    "/clock/begin", {}, request_id="boundary"
                )
                self.assertEqual((status, body), (200, {"receipt": 123}))
        status, body = await self.request("/clock/begin", {}, request_id="boundary")
        self.assertEqual((status, body), (200, {"receipt": 123}))
        self.assertEqual(len(calls), 1)

    async def test_long_mutation_is_polled_without_reexecution(self):
        from unittest.mock import patch

        release = asyncio.Event()
        calls = []

        async def slow(path, params):
            calls.append((path, params))
            await release.wait()
            return {"receipt": 123}

        self.service.dispatch = slow
        try:
            with patch("lifeworld.time_runtime.daemon.MUTATION_POLL_SECONDS", 0.01):
                status, body = await self.request("/clock/begin", {}, request_id="long")
                self.assertEqual(status, 202)
                self.assertEqual(body, {"pending": True, "request_id": "long"})
                status, _ = await self.request("/clock/begin", {}, request_id="long")
                self.assertEqual(status, 202)
                release.set()
                status, body = await self.request("/clock/begin", {}, request_id="long")
                self.assertEqual((status, body), (200, {"receipt": 123}))
                self.assertEqual(len(calls), 1)
        finally:
            release.set()

    async def test_operation_timeout_is_not_an_http_request_framing_error(self):
        async def timed_out(path, params):
            raise TimeoutError(
                "native guest startup exceeded 600s at guest_process_ready"
            )

        self.service.dispatch = timed_out
        status, body = await self.request("/start", {})
        self.assertEqual(status, 504)
        self.assertIn("guest_process_ready", body["error"])
        self.assertNotIn("framing", body["error"])

    async def test_operation_eof_is_not_an_http_request_framing_error(self):
        async def closed_channel(path, params):
            raise asyncio.IncompleteReadError(b"", 24)

        self.service.dispatch = closed_channel
        status, body = await self.request("/process/open", {})
        self.assertEqual(status, 500)
        self.assertIn("24", body["error"])

    async def test_desktop_input_and_stream_wait_do_not_hold_an_extra_host_owner(self):
        process = await self.guest.open_native_process(
            ["desktop-fixture"],
            {},
            "/home/user",
            log_dir=self.service.evidence_root / "capture-fixture",
            episode_primary=False,
        )
        self.service.capture_process = process
        entered, release = asyncio.Event(), asyncio.Event()
        send = process.send

        async def guest_owned_input(data):
            entered.set()
            await release.wait()
            return await send(data)

        process.send = guest_owned_input
        command = asyncio.create_task(
            self.service.desktop_command({"command": "screenshot", "params": {}})
        )
        try:
            await entered.wait()
            self.assertFalse(self.guest.clock.active)
            release.set()
            await asyncio.sleep(0)
            self.assertFalse(command.done())
            self.assertFalse(self.guest.clock.active)
            process.output(b'{"success":true}\n')
            self.assertTrue((await command)["success"])
            self.assertEqual(process.returned, [21])
            self.assertFalse(self.guest.clock.active)
        finally:
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)

    async def test_fatal_desktop_result_is_sticky_and_is_not_replayed(self):
        process = await self.guest.open_native_process(
            ["desktop-fixture"],
            {},
            "/home/user",
            log_dir=self.service.evidence_root / "fatal-capture",
            episode_primary=False,
        )
        self.service.capture_process = process
        process.output(b'{"success":false,"fatal":true,"error":"X11 deadline"}\n')
        result = await self.service.desktop_command(
            {"command": "screenshot", "params": {}}
        )
        self.assertFalse(result["success"])
        self.assertEqual(
            self.service.status()["desktop_failure"]["message"], "X11 deadline"
        )
        await self.service.desktop_command({"command": "screenshot", "params": {}})
        self.assertEqual(len(process.sent), 1)

    async def test_read_only_timeout_is_a_gap_and_next_frame_retains_real_receipt(self):
        process = await self.guest.open_native_process(
            ["desktop-fixture"],
            {},
            "/home/user",
            log_dir=self.service.evidence_root / "recoverable-capture",
            episode_primary=False,
        )
        self.service.capture_process = process
        process.output(
            b'{"success":false,"retryable":true,"code":"desktop_timeout","error":"capture timeout"}\n'
        )
        result = await self.service.desktop_command(
            {"command": "screenshot", "params": {}}
        )
        self.assertTrue(result["retryable"])
        self.assertIsNone(self.service.desktop_failure)
        self.assertNotIn("image_data", result)
        process.output(
            b'{"success":true,"image_data":"actual-new-frame"}\n', receipt=22
        )
        result = await self.service.desktop_command(
            {"command": "screenshot", "params": {}}
        )
        self.assertEqual(result["image_data"], "actual-new-frame")
        self.assertEqual(result["source"]["receipt"], 22)
        self.assertEqual(self.service.capture_failures, 0)
        self.assertEqual(len(process.sent), 2)

    async def test_repeated_observation_failure_has_a_finite_budget(self):
        process = await self.guest.open_native_process(
            ["desktop-fixture"],
            {},
            "/home/user",
            log_dir=self.service.evidence_root / "capture-limit",
            episode_primary=False,
        )
        self.service.capture_process = process
        for attempt in range(3):
            process.output(
                b'{"success":false,"retryable":true,"code":"desktop_timeout","error":"capture timeout"}\n',
                receipt=21 + attempt,
            )
            result = await self.service.desktop_command(
                {"command": "screenshot", "params": {}}
            )
            self.assertEqual(result["fatal"], attempt == 2)
        await self.service.desktop_command({"command": "screenshot", "params": {}})
        self.assertEqual(len(process.sent), 3)
        self.assertIsNotNone(self.service.desktop_failure)

    async def test_failed_guest_keeps_cause_and_rejects_snapshot(self):
        self.guest.failure.set_result(RuntimeError("kernel host mapping exhausted"))
        status, body = await self.request("/status", {}, get=True, mutate=False)
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "failed")
        self.assertEqual(body["failure"], "kernel host mapping exhausted")
        status, body = await self.request("/snapshot/stat", {"path": "/home/user"})
        self.assertEqual(status, 500)
        self.assertIn("kernel host mapping exhausted", body["error"])

    async def test_finished_responses_release_capacity_even_when_proxy_keeps_alive(
        self,
    ):
        from lifeworld.time_runtime.daemon import MAX_HTTP_CONNECTIONS

        host, port = self.address["private"]
        writers = []
        try:
            for _ in range(MAX_HTTP_CONNECTIONS + 8):
                reader, writer = await asyncio.open_connection(host, port)
                writers.append(writer)
                writer.write(
                    b"GET /status HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer "
                    + b"a" * 32
                    + b"\r\nConnection: keep-alive\r\n\r\n"
                )
                await writer.drain()
                response = await asyncio.wait_for(reader.read(), 2)
                head, data = response.split(b"\r\n\r\n", 1)
                headers = dict(row.split(b": ", 1) for row in head.split(b"\r\n")[1:])
                self.assertTrue(head.startswith(b"HTTP/1.1 200"))
                self.assertEqual(headers[b"Connection"], b"close")
                self.assertEqual(len(data), int(headers[b"Content-Length"]))
                self.assertEqual(json.loads(data)["run_id"], "fixture-run")
        finally:
            for writer in writers:
                writer.close()
            for writer in writers:
                await writer.wait_closed()

    async def test_private_connection_admits_only_one_framed_request(self):
        host, port = self.address["private"]
        reader, writer = await asyncio.open_connection(host, port)
        try:
            request = (
                b"GET /status HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer "
                + b"a" * 32
                + b"\r\n\r\n"
            )
            writer.write(request + request)
            await writer.drain()
            response = await asyncio.wait_for(reader.read(), 2)
            self.assertEqual(response.count(b"HTTP/1.1 200"), 1)
            self.assertIn(b"Connection: close\r\n", response)
        finally:
            writer.close()
            await writer.wait_closed()

    async def asyncSetUp(self):
        import tempfile

        self.temporary = tempfile.TemporaryDirectory()
        self.guest = FixtureGuest()

        async def factory():
            return self.guest

        self.service = NativeGuestService(
            factory,
            run_id="fixture-run",
            evidence_root=Path(self.temporary.name) / "evidence",
        )
        self.daemon = NativeGuestDaemon(
            self.service, token="a" * 32, cua_token="b" * 32
        )
        self.address = await self.daemon.listen(private_port=0, cua_port=0)
        self.serial = 0
        status, _ = await self.request("/start", {})
        self.assertEqual(status, 200)

    async def asyncTearDown(self):
        await self.daemon.close()
        self.temporary.cleanup()

    async def request(
        self,
        path,
        params,
        *,
        surface="private",
        token=None,
        mutate=True,
        request_id=None,
        get=False,
    ):
        self.serial += 1
        body = (
            {
                "request_id": request_id or "request-" + str(self.serial),
                "params": params,
            }
            if mutate
            else params
        )
        data = b"" if get else json.dumps(body).encode()
        host, port = self.address[surface]
        reader, writer = await asyncio.open_connection(host, port)
        auth = token or ("a" * 32 if surface == "private" else "b" * 32)
        writer.write(
            (
                f"{'GET' if get else 'POST'} {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {auth}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + data
        )
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
        if b"text/event-stream" in head:
            response = next(
                line[6:] for line in response.splitlines() if line.startswith(b"data: ")
            )
        return status, json.loads(response)

    async def open(self, **extra):
        status, result = await self.request(
            "/process/open",
            {
                "argv": ["python3", "-u"],
                "env": {},
                "cwd": "/home/user",
                "episode_primary": True,
                "log_id": "stream",
                **extra,
            },
        )
        self.assertEqual(status, 200, result)
        return result["process_id"]

    async def test_authentication_and_facade_never_expose_private_metadata(self):
        status, result = await self.request("/status", {}, get=True)
        self.assertEqual((status, result["clock"]), (200, {"now_ns": 10}))
        self.assertEqual(
            result["process_output_ownership"],
            {"owners": [], "total_receipts": 0, "truncated": False},
        )
        status, _ = await self.request("/status", {}, token="b" * 32, get=True)
        self.assertEqual(status, 401)
        status, result = await self.request("/status", {}, surface="cua", get=True)
        self.assertEqual((status, result), (200, {"status": "ok"}))
        status, _ = await self.request(
            "/evidence/read", {}, surface="cua", mutate=False
        )
        self.assertEqual(status, 404)
        status, _ = await self.request(
            "/process/open",
            {
                "argv": ["id"],
                "env": {},
                "cwd": "/",
                "episode_primary": False,
                "process_user": "root",
            },
        )
        self.assertEqual(status, 400)
        self.assertFalse(self.guest.openings)

    async def test_private_force_close_preserves_native_exit_receipt(self):
        key = await self.open()
        status, _ = await self.request("/process/" + key + "/close", {"force": "yes"})
        self.assertEqual(status, 400)
        self.assertFalse(self.guest.processes[0].closed)
        status, result = await self.request(
            "/process/" + key + "/close", {"force": True}
        )
        self.assertEqual(status, 200)
        self.assertTrue(self.guest.processes[0].force_closed)
        self.assertEqual(result["kind"], "exit")
        self.assertEqual(result["finalization_world_time_ns"], EPOCH + 31)

    async def test_replay_and_evidence_read_never_duplicate_or_ack_native_actions(self):
        key = await self.open()
        self.assertTrue(self.guest.openings[0]["episode_primary"])
        path = "/process/" + key
        for _ in range(2):
            status, receipt = await self.request(
                path + "/send",
                {"data_b64": base64.b64encode(b"GO\n").decode()},
                request_id="same-input",
            )
            self.assertEqual(status, 200)
        self.assertEqual(self.guest.processes[0].sent, [b"GO\n"])
        status, _ = await self.request(
            path + "/send", {"data_b64": "WA=="}, request_id="same-input"
        )
        self.assertEqual(status, 400)
        status, _ = await self.request(
            "/bootstrap/complete", {"process_id": key, "receipt": receipt["receipt"]}
        )
        self.assertEqual(status, 200)
        process = self.guest.processes[0]
        process.output()
        results = []
        for _ in range(2):
            status, result = await self.request(
                path + "/receive", {"sequence": 0, "wait_seconds": 0.05}, mutate=False
            )
            self.assertEqual(status, 200)
            results.append(result)
        self.assertEqual(results[0], results[1])
        status, evidence = await self.request(
            "/evidence/read",
            {"log_id": "stream", "name": "stdout.jsonl", "offset": 0, "length": 100},
            mutate=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(base64.b64decode(evidence["content_b64"]), b'{"ok":true}\n')
        self.assertEqual(process.returned, [])
        for _ in range(2):
            status, _ = await self.request(
                path + "/ack", {"sequence": 0, "receipt": 21}, request_id="same-ack"
            )
            self.assertEqual(status, 200)
        self.assertEqual(process.returned, [21])
        status, _ = await self.request(path + "/ack", {"sequence": 0, "receipt": 21})
        self.assertEqual(status, 400)

    async def test_exit_is_not_an_output_ack_and_keeps_both_source_times(self):
        key = await self.open()
        process = self.guest.processes[0]
        result = await process.close()
        process.outputs.put_nowait(result)
        status, output = await self.request(
            "/process/" + key + "/receive",
            {"sequence": 0, "wait_seconds": 0.05},
            mutate=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(output["output"]["world_time_ns"], EPOCH + 30)
        self.assertEqual(output["output"]["finalization_world_time_ns"], EPOCH + 31)
        status, _ = await self.request(
            "/process/" + key + "/ack", {"sequence": 0, "receipt": 30}
        )
        self.assertEqual(status, 400)
        self.assertEqual(process.returned, [])

    async def test_clock_owner_abort_and_host_path_rejection(self):
        await self.open()
        status, _ = await self.request(
            "/clock/begin", {"identity": "stdio:stream:chunk:123", "atomic": False}
        )
        self.assertEqual(status, 200)
        self.assertIn("remote:stdio:stream:chunk:123", self.guest.clock.active)
        status, _ = await self.request(
            "/evidence/read",
            {
                "log_id": "stream",
                "name": "../../etc/passwd",
                "offset": 0,
                "length": 100,
            },
            mutate=False,
        )
        self.assertEqual(status, 400)
        status, _ = await self.request("/abort", {"message": "malformed native frame"})
        self.assertEqual(status, 200)
        self.assertTrue(self.guest.failure.done())
        self.assertIn("remote:stdio:stream:chunk:123", self.guest.clock.active)
        status, _ = await self.request(
            "/clock/finish", {"identity": "stdio:stream:chunk:123"}
        )
        self.assertEqual(status, 500)

    async def test_poll_timeout_does_not_cancel_backend_receive(self):
        key = await self.open()
        status, output = await self.request(
            "/process/" + key + "/receive",
            {"sequence": 0, "wait_seconds": 0.01},
            mutate=False,
        )
        self.assertEqual((status, output["pending"]), (200, True))
        self.assertFalse(self.service.processes[key].pending.done())
        self.guest.processes[0].output()
        status, output = await self.request(
            "/process/" + key + "/receive",
            {"sequence": 0, "wait_seconds": 0.05},
            mutate=False,
        )
        self.assertEqual(status, 200)
        self.assertEqual(output["output"]["receipt"], 21)

    async def test_private_cua_command_is_guest_owned_and_preserves_source_receipt(
        self,
    ):
        task = asyncio.create_task(
            self.request(
                "/cmd",
                {"command": "run_command", "params": {"command": "printf hi"}},
                surface="cua",
                mutate=False,
            )
        )
        while not self.guest.processes:
            await asyncio.sleep(0)
        opening = self.guest.openings[0]
        self.assertEqual(opening["process_user"], "user")
        self.assertFalse(opening["episode_primary"])
        self.assertTrue(opening["unrestricted_work"])
        self.assertEqual(opening["argv"], ["/bin/bash", "-lc", "printf hi"])
        process = self.guest.processes[0]
        process.output(b"hi")
        result = await process.close()
        process.outputs.put_nowait(result)
        status, output = await task
        self.assertEqual(status, 200)
        self.assertEqual(
            set(output), {"success", "stdout", "stderr", "return_code", "source"}
        )
        self.assertEqual(set(output["source"]), {"world_time_ns", "receipt"})
        self.assertEqual(output["stdout"], "hi")

    async def test_recording_reuses_persona_process_with_fresh_source_receipts(self):
        for index in range(2):
            task = asyncio.create_task(
                self.service.cua({"command": "screenshot", "params": {}})
            )
            while (
                not self.guest.processes or len(self.guest.processes[0].sent) <= index
            ):
                await asyncio.sleep(0)
            process = self.guest.processes[0]
            process.output(
                json.dumps({"success": True, "image_data": str(index)}).encode()
                + b"\n",
                receipt=40 + index,
            )
            result = await task
            self.assertEqual(result["image_data"], str(index))
            self.assertEqual(
                result["source"], {"world_time_ns": EPOCH + 20, "receipt": 40 + index}
            )
        self.assertEqual(len(self.guest.processes), 1)
        self.assertEqual(process.returned, [40, 41])
        self.assertEqual(self.guest.openings[0]["process_user"], "user")
        self.assertFalse(self.guest.openings[0]["episode_primary"])

    async def test_concurrent_screenshots_share_capture_while_guest_is_parked(self):
        from unittest.mock import patch

        with patch("lifeworld.time_runtime.daemon.DESKTOP_PROGRESS_POLL_SEC", 0.01):
            tasks = [
                asyncio.create_task(
                    self.service.cua({"command": "screenshot", "params": {}})
                )
                for _ in range(3)
            ]
            while not self.guest.processes or not self.guest.processes[0].sent:
                await asyncio.sleep(0)
            process = self.guest.processes[0]
            await asyncio.sleep(0.06)
            self.assertEqual(len(process.sent), 1)
            self.assertFalse(any(task.done() for task in tasks))
            process.output(b'{"success":true,"image_data":"actual"}\n', receipt=48)
            results = await asyncio.gather(*tasks)
        self.assertEqual([v["source"]["receipt"] for v in results], [48, 48, 48])
        self.assertEqual(process.returned, [48])

    async def test_screenshot_stream_heartbeats_before_actual_capture(self):
        import httpx
        from unittest.mock import patch

        release = asyncio.Event()

        async def slow(_body):
            await release.wait()
            return {"success": True, "image_data": "actual"}

        self.service.cua = slow
        host, port = self.address["cua"]
        with patch("lifeworld.time_runtime.daemon.CUA_HEARTBEAT_SEC", 0.01):
            # This tests heartbeat reads, not local connection scheduling.
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(0.2, connect=5.0)
            ) as client:
                async with client.stream(
                    "POST",
                    f"http://{host}:{port}/cmd",
                    headers={"Authorization": "Bearer " + "b" * 32},
                    json={"command": "screenshot", "params": {}},
                ) as response:
                    heartbeats = 0
                    async for line in response.aiter_lines():
                        if line.startswith(":"):
                            heartbeats += 1
                            if heartbeats == 4:
                                release.set()
                        elif line.startswith("data: "):
                            self.assertEqual(
                                json.loads(line[6:]),
                                {"success": True, "image_data": "actual"},
                            )
                    self.assertGreaterEqual(heartbeats, 4)

    async def test_desktop_still_times_out_when_computer_executes_without_output(self):
        from unittest.mock import patch

        task = asyncio.create_task(
            self.service.cua({"command": "screenshot", "params": {}})
        )
        with patch("lifeworld.time_runtime.daemon.DESKTOP_PROGRESS_POLL_SEC", 0.01):
            while not self.guest.processes or not self.guest.processes[0].sent:
                await asyncio.sleep(0)
            self.guest.calendar.now_ns = 301_000_000_000
            result = await task
            self.assertFalse(result["success"])
            self.assertTrue(result["retryable"])
            self.assertIn("computer execution", result["error"])
            self.assertTrue(self.guest.processes[0].closed)
        self.assertFalse(self.guest.clock.active)

    async def test_teardown_during_start_waits_and_cannot_leak_a_late_guest(self):
        started, release = asyncio.Event(), asyncio.Event()
        late = FixtureGuest()

        async def factory():
            started.set()
            await release.wait()
            return late

        service = NativeGuestService(
            factory, run_id="late-run", evidence_root=Path(self.temporary.name) / "late"
        )
        starting = asyncio.create_task(service.start())
        await started.wait()
        closing = asyncio.create_task(service.close())
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaisesRegex(RuntimeError, "closed during startup"):
            await starting
        self.assertEqual(await closing, {"closed": True})
        self.assertTrue(late.closing)
        self.assertEqual(service.state, "closed")

    async def test_dropped_open_response_can_be_retried_without_second_spawn(self):
        params = {
            "argv": ["true"],
            "env": {},
            "cwd": "/home/user",
            "episode_primary": True,
            "log_id": "drop-stream",
        }
        body = json.dumps({"request_id": "dropped-open", "params": params}).encode()
        reader, writer = await asyncio.open_connection(*self.address["private"])
        writer.write(
            f"POST /process/open HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {'a' * 32}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        status, result = await self.request(
            "/process/open", params, request_id="dropped-open"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.guest.openings), 1)
        self.assertEqual(result["pid"], self.guest.processes[0].pid)

    async def test_shutdown_closes_accepted_connections_before_joining_listeners(self):
        reader, writer = await asyncio.open_connection(*self.address["private"])
        writer.write(
            f"POST /process/open HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {'a' * 32}\r\nContent-Length: 100\r\n\r\n{{".encode()
        )
        await writer.drain()
        while not self.daemon.handlers:
            await asyncio.sleep(0)
        try:
            await asyncio.wait_for(self.daemon.close(), timeout=1)
            # Closing a socket with an incomplete request may produce TCP RST
            # rather than FIN. Both retire it; neither may dispatch the input.
            try:
                self.assertEqual(await reader.read(), b"")
            except ConnectionResetError:
                pass
            self.assertFalse(self.daemon.handlers)
            self.assertEqual(self.service.state, "closed")
            self.assertEqual(self.guest.openings, [])
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionResetError:
                pass

    async def test_failed_factory_result_is_cleaned_up_and_status_stays_readable(self):
        guest = FixtureGuest()
        guest.clock = None
        guest.processes = None

        async def factory():
            return guest

        # An incomplete factory result still owns native resources to close.
        async def close():
            guest.closing = True

        guest.close = close
        service = NativeGuestService(
            factory,
            run_id="unstarted",
            evidence_root=Path(self.temporary.name) / "unstarted",
        )
        with self.assertRaisesRegex(RuntimeError, "unstarted guest"):
            await service.start()
        self.assertTrue(guest.closing)
        self.assertEqual(
            service.status(),
            {
                "run_id": "unstarted",
                "state": "failed",
                "desktop_failure": None,
                "capabilities": ["native_output_batches"],
                "failure": "RuntimeError: native factory returned an unstarted guest",
            },
        )

    async def test_private_computer_sse_preserves_display_and_screenshot(
        self,
    ):
        node = shutil.which("node")
        if node is None:
            self.skipTest("requires Node for an independent SSE consumer")
        host, port = self.address["cua"]
        script = """
async function command(name) {
  const response = await fetch(ENDPOINT + '/cmd', {
    method: 'POST', headers: { Authorization: 'Bearer ' + 'b'.repeat(32), 'Content-Type': 'application/json' },
    body: JSON.stringify({command:name,params:{}}),
  });
  if (!response.ok || !response.headers.get('content-type').startsWith('text/event-stream')) throw Error('invalid SSE response');
  const body = await response.text();
  const rows = body.split('\\n').filter(line => line.startsWith('data: '));
  if (rows.length !== 1) throw Error('invalid SSE record count');
  return JSON.parse(rows[0].slice(6));
}
const size = (await command('get_screen_size')).size;
const shot = await command('screenshot');
shot.base64 = shot.image_data;
shot.mimeType = 'image/png';
if (size.width !== 1280 || size.height !== 800 || shot.mimeType !== 'image/png') {
  throw new Error('computer response violated the existing client contract');
}
if (Buffer.from(shot.base64, 'base64').subarray(0, 8).toString('hex') !== '89504e470d0a1a0a') {
  throw new Error('client did not receive the screenshot bytes');
}
console.log('computer client accepted display and screenshot');
""".replace("ENDPOINT", json.dumps(f"http://{host}:{port}"))
        node_process = await asyncio.create_subprocess_exec(
            node,
            "--input-type=module",
            "-e",
            script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(10):
                for index, output in enumerate(
                    (
                        b'{"success":true,"size":{"width":1280,"height":800}}\n',
                        b'{"success":true,"image_data":"iVBORw0KGgo="}\n',
                    )
                ):
                    while (
                        not self.guest.processes
                        or len(self.guest.processes[0].sent) <= index
                    ):
                        if node_process.returncode is not None:
                            _, error = await node_process.communicate()
                            self.fail(error.decode())
                        await asyncio.sleep(0.01)
                    process = self.guest.processes[0]
                    process.output(output, receipt=21 + index)
                stdout, stderr = await node_process.communicate()
            self.assertEqual(node_process.returncode, 0, stderr.decode())
            self.assertIn(b"accepted display and screenshot", stdout)
        finally:
            if node_process.returncode is None:
                node_process.kill()
                await node_process.wait()
