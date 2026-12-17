import asyncio
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from lifeworld.time_runtime.memory import GuestMemory


class GuestMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_failure_retains_stderr_and_does_not_claim_release(self):
        with tempfile.TemporaryDirectory() as root:
            memory = GuestMemory(root)
            error = subprocess.CalledProcessError(
                32, ["umount", str(memory.path)], stderr=b"target is busy\n"
            )
            with patch("lifeworld.time_runtime.memory.subprocess.run") as command:
                await memory.start(4096)
                command.side_effect = error
                with self.assertRaises(subprocess.CalledProcessError) as captured:
                    await memory.close()
                self.assertIs(captured.exception, error)
                self.assertTrue(memory.created)
                self.assertTrue(memory.mounted)
                self.assertTrue(memory.path.is_dir())
                evidence = json.loads((Path(root) / "memory-close-failure.json").read_text())
                self.assertEqual(evidence["stderr"], "target is busy\n")
                self.assertTrue(any("target is busy" in note for note in error.__notes__))
                with self.assertRaises(subprocess.CalledProcessError):
                    await memory.close()
                # A second caller observes the same completed transaction;
                # there is no blind retry that could hide unresolved ownership.
                self.assertEqual(command.call_count, 2)

    async def test_concurrent_close_unmounts_once(self):
        with tempfile.TemporaryDirectory() as root:
            memory = GuestMemory(root)
            with patch("lifeworld.time_runtime.memory.subprocess.run") as command:
                await memory.start(4096)
                await asyncio.gather(memory.close(), memory.close())
                self.assertEqual(command.call_count, 2)

    async def test_budget_is_bounded_and_disk_evidence_survives(self):
        with tempfile.TemporaryDirectory() as root:
            disk = Path(root) / "disk.cow"
            disk.write_bytes(b"evidence")
            memory = GuestMemory(root)
            with patch("lifeworld.time_runtime.memory.subprocess.run") as command:
                await memory.start(4096)
                options = command.call_args.args[0]
                self.assertIn("size=4160m,mode=0700,nosuid,nodev,exec", options)
                self.assertEqual(memory.path.stat().st_mode & 0o777, 0o700)
                await memory.close()
                self.assertEqual(
                    command.call_args.args[0], ["umount", str(memory.path)]
                )
            self.assertFalse(memory.path.exists())
            self.assertEqual(disk.read_bytes(), b"evidence")

    async def test_mount_failure_never_leaves_disk_backing(self):
        with tempfile.TemporaryDirectory() as root:
            memory = GuestMemory(root)
            with patch(
                "lifeworld.time_runtime.memory.subprocess.run",
                side_effect=subprocess.CalledProcessError(1, "mount"),
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    await memory.start(4096)
            self.assertFalse(memory.path.exists())

    async def test_cancellation_joins_mount_then_unmounts(self):
        with tempfile.TemporaryDirectory() as root:
            memory = GuestMemory(root)
            entered, release = threading.Event(), threading.Event()
            commands = []

            def command(argv, **kwargs):
                commands.append(argv[0])
                if argv[0] == "mount":
                    entered.set()
                    release.wait(5)

            with patch(
                "lifeworld.time_runtime.memory.subprocess.run", side_effect=command
            ):
                task = asyncio.create_task(memory.start(4096))
                await asyncio.to_thread(entered.wait, 5)
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(commands, ["mount", "umount"])
            self.assertFalse(memory.path.exists())
