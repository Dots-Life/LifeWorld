"""Task execution ownership over a persistent desktop and one clock owner.

Normal execution completion never freezes or snapshots the computer. Joint
persistence belongs to explicit workspace suspension, not to a conversation turn.
"""

from __future__ import annotations

import asyncio
import re
import time
import json
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from uuid import uuid4


class WorkspaceHandoff(TypedDict):
    world_start_ns: int
    world_ready_ns: int
    workspace_id: str
    run_id: str
    epoch: int
    world_initial_input_ns: NotRequired[int]
    initial_input_receipt: NotRequired[int | str]


class NativeWorkspace:
    def __init__(self, service):
        self.service = service
        self.prepared = False
        self.active_run = None
        self.completed_runs = set()
        self.epoch = 0
        self.handoff: WorkspaceHandoff | None = None
        self.pace = None
        self.failure = None
        self.lock = asyncio.Lock()
        self.fence = 0
        self.lease_deadline = 0.0
        self.lease_watch = None
        self.retention_deadline = None

    def authorize(self, fence):
        if (
            str(self.fence) != fence
            or self.fence < 1
            or time.monotonic() >= self.lease_deadline
        ):
            raise PermissionError("workspace controller lease is no longer valid")

    async def lease(self, fence, seconds):
        if (
            type(fence) is not int
            or fence < 1
            or type(seconds) not in (int, float)
            or not 1 <= seconds <= 90
        ):
            raise ValueError("workspace requires a positive fence and bounded lease")
        if fence < self.fence or (
            fence == self.fence and time.monotonic() >= self.lease_deadline
        ):
            raise PermissionError("expired workspace fence cannot be renewed")
        self.fence = fence
        self.lease_deadline = time.monotonic() + seconds
        if self.lease_watch is None or self.lease_watch.done():
            self.lease_watch = asyncio.create_task(self._watch_lease())
        return {"fence": fence, "expires_in": seconds}

    async def _watch_lease(self):
        while self.service.state not in {"closing", "closed", "failed"}:
            await asyncio.sleep(max(0.05, self.lease_deadline - time.monotonic()))
            if time.monotonic() < self.lease_deadline:
                continue
            if self.active_run is not None:
                self.failure = "controller_lease_expired"
                guest = self.service.ready()
                primary = guest.processes.primary_id
                if primary is not None and not guest.processes.terminal:
                    await guest.processes.request(
                        "signal", {"process": primary, "signal": 9}
                    )
            return

    async def interrupt(self, run_id):
        guest = self.service.ready()
        if run_id != self.active_run:
            raise ValueError("execution identity changed")
        primary = guest.processes.primary_id
        if primary is None:
            self.failure = "execution_handoff_incomplete"
            await guest.processes.abort_workspace_setup()
            return await self.finish(run_id)
        if not guest.processes.terminal:
            await guest.processes.request("signal", {"process": primary, "signal": 9})
            await asyncio.wait_for(asyncio.shield(guest.processes.terminal_signal), 60)
        return await self.finish(run_id)

    def status(self):
        terminal = (
            self.service.guest is not None and self.service.guest.processes.terminal
        )
        state = "preparing"
        if self.prepared:
            state = "finalizing" if terminal else "busy" if self.active_run else "ready"
        if self.failure is not None:
            state = "recovering"
        return {
            "state": state,
            "active_run": self.active_run,
            "epoch": self.epoch,
            "failure": self.failure,
            "fence": self.fence,
        }

    async def _hold_pace(self):
        if self.pace is None:
            guest = self.service.ready()
            self.pace = guest.calendar.operation(
                "workspace:idle:" + uuid4().hex, fresh_world=False
            )
            await self.pace.__aenter__()

    async def prepare(self):
        guest = self.service.ready()
        if self.prepared or guest.processes.primary_id is not None:
            raise ValueError("workspace must become ready before any task is attached")
        await self._hold_pace()
        if guest._handoff_operation is None:
            raise ValueError("workspace has no owned bootstrap handoff")
        await guest._handoff_operation.__aexit__(None, None, None)
        guest._handoff_operation = None
        self.prepared = True
        return {
            **self.status(),
            "world_ready_ns": guest.calendar.epoch_ns + guest.calendar.now_ns,
        }

    async def begin(self, run_id):
        guest = self.service.ready()
        if (
            not self.prepared
            or self.failure is not None
            or self.active_run is not None
            or guest.processes.terminal
            or run_id in self.completed_runs
            or type(run_id) is not str
            or not re.fullmatch(r"run-[a-f0-9]{32}", run_id)
        ):
            raise ValueError("workspace cannot attach this execution")
        self.active_run = run_id
        instant = guest.calendar.epoch_ns + guest.calendar.now_ns
        self.handoff = {
            "world_start_ns": instant,
            "world_ready_ns": instant,
            "workspace_id": self.service.run_id,
            "run_id": run_id,
            "epoch": self.epoch,
        }
        return self.status()

    async def complete_bootstrap(self, receipt):
        if self.active_run is None or self.pace is None:
            raise ValueError("workspace input requires an attached execution")
        # begin() creates this record together with active_run; keep the same
        # runtime state machine and make its existing association explicit.
        handoff = cast(WorkspaceHandoff, self.handoff)
        if receipt.world_time_ns < handoff["world_ready_ns"]:
            raise ValueError("workspace input precedes its execution binding")
        handoff.update(
            world_initial_input_ns=receipt.world_time_ns,
            initial_input_receipt=receipt.receipt,
        )
        await self.pace.__aexit__(None, None, None)
        self.pace = None

    async def execution_ended(self):
        # An ended Agent hands time eligibility to the human at the desktop.
        # This owner prevents fast-forward while allowing normal paced time.
        await self._hold_pace()

    async def finish(self, run_id):
        guest = self.service.ready()
        if run_id != self.active_run or not guest.processes.terminal:
            raise ValueError("workspace execution has not actually ended")
        self.failure = "execution_handoff_incomplete"
        retiring = [
            process
            for process in self.service.processes.values()
            if process.workspace_epoch == self.epoch
        ]
        # The kernel has reported actual execution reaping. Seal admission
        # before joining in-flight transfers, including a lost controller's
        # batches which its expired fence can no longer return over HTTP.
        for process in retiring:
            process.retiring = True
        pending = [task for task in self.service.command_tasks if not task.done()]
        pending.extend(
            task
            for _, task in self.service.requests.values()
            if not task.done() and not task.get_name().startswith("native:/workspace/")
        )
        if pending:
            _, remaining = await asyncio.wait(pending, timeout=30)
            if remaining:
                raise RuntimeError("prior desktop operations have not retired")
        await self._hold_pace()
        # Only controller-owned holds are retired here. Engine/NPC time owners
        # continue independently; they are never cleared to manufacture progress.
        for key, state in tuple(self.service.operations.items()):
            if state == "opening":
                raise RuntimeError("prior controller clock admission is unresolved")
            if state == "active":
                await guest.clock.transition("finish", "remote:" + key)
                self.service.operations[key] = "finished"
        for process in retiring:
            for lease_id in tuple(process.batches):
                # Unknown/unfinished ownership fails closed and leaves the
                # Workspace in recovering, never READY with a hidden old owner.
                await process.release_output(lease_id)
        await guest.processes.next_workspace_episode()
        self.epoch += 1
        self.service.capture_process = None
        self.completed_runs.add(self.active_run)
        self.active_run = None
        self.failure = None
        return {**self.status(), "previous_work_reaped": True}

    async def dispatch(self, path, params):
        async with self.lock:
            if path == "/workspace/files":
                if self.status()["state"] != "ready":
                    raise ValueError(
                        "user files are observed when the computer is idle"
                    )
                source = Path(__file__).with_name("workspace_files.py").read_text()
                result = await self.service.run_guest(
                    ["/usr/bin/python3", "-I", "-c", source, json.dumps(params)],
                    timeout=30,
                )
                if result["return_code"] != 0:
                    raise ValueError("user file request was rejected")
                return {**json.loads(result["stdout"]), "source": result["source"]}
            if path == "/workspace/retention" and set(params) == {"seconds"}:
                seconds = params["seconds"]
                if type(seconds) is not int or not 60 <= seconds <= 604800:
                    raise ValueError(
                        "workspace retention must be bounded to 60..604800 seconds"
                    )
                self.retention_deadline = time.monotonic() + seconds
                return {"retained_for_seconds": seconds}
            if path == "/workspace/lease" and set(params) == {"fence", "seconds"}:
                return await self.lease(params["fence"], params["seconds"])
            if path == "/workspace/ready" and params == {}:
                return await self.prepare()
            if path == "/workspace/begin" and set(params) == {"run_id"}:
                return await self.begin(params["run_id"])
            if path == "/workspace/finish" and set(params) == {"run_id"}:
                return await self.finish(params["run_id"])
            if path == "/workspace/interrupt" and set(params) == {"run_id"}:
                return await self.interrupt(params["run_id"])
            raise ValueError("invalid workspace lifecycle operation")
