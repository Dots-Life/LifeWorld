"""JSON-RPC over the native CLI's standard streams, owned by the CUA driver."""

from __future__ import annotations

import asyncio
import json

from harbor.models.trial.outcome import (
    WorldEngineFaultError,
    deterministic_model_failure,
)


class NativeProtocolError(WorldEngineFaultError):
    def __init__(self, message):
        super().__init__(
            message,
            code="native_harness_protocol_failed",
            phase="agent_execution",
            retryable=not deterministic_model_failure(message),
        )


class NativeRequestRejected(NativeProtocolError):
    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = details


class NativeJsonRpc:
    def __init__(
        self, transport, *, server_request, notification=None, server_response=None
    ):
        self.transport = transport
        self.server_request = server_request
        self.notification = notification
        self.server_response = server_response
        self.pending = {}
        self.cancelled_requests = set()
        self.events = asyncio.Queue()
        self.serial = 0
        self.reader = None
        self.handlers = set()
        self.closed = False
        self.shutdown_complete = False
        self.observed_failure = False
        self.lease_serial = 0
        self.leases = {}
        self.held = {}

    async def _retain(self, message, label):
        self.lease_serial += 1
        identity = self.lease_serial
        handle = await self.transport.retain_message(message, f"rpc:{identity}:{label}")
        if handle is None:
            return None
        self.leases[identity] = handle
        return identity

    def _adopt(self, owner, lease):
        if lease is not None:
            self.held.setdefault(owner, set()).add(lease)

    async def _finish(self, lease):
        if lease is None or lease not in self.leases:
            return
        await self.transport.finish_message(self.leases[lease])
        self.leases.pop(lease)

    async def finish_current(self):
        """The caller has finished processing its native response or event."""
        await self.finish_owner(asyncio.current_task())

    async def finish_owner(self, owner):
        """Release a completed consumer after its caller commits the delivery.

        A later idle wait can run in a new TaskGroup child. Ownership remains
        continuous across that task change; it is never recreated from time.
        """
        for lease in self.held.pop(owner, set()):
            await self._finish(lease)

    def transfer_owner(self, source, target):
        """Move frames a finished child task consumed to the task that now owns
        the turn (v3.6 I-22); the target releases them on its next event."""
        leases = self.held.pop(source, set())
        if leases:
            self.held.setdefault(target, set()).update(leases)

    async def connect(self):
        await self.transport.connect()
        self.reader = asyncio.create_task(self._read())

    async def _answer(self, message, lease):
        self._adopt(asyncio.current_task(), lease)
        try:
            answer = await self.server_request(
                message["method"], message.get("params") or {}
            )
        except Exception as error:
            self.observed_failure = True
            response = {
                "id": message["id"],
                "error": {"code": -32000, "message": str(error)},
            }
            await self.send(response)
            if self.server_response is not None:
                await self.server_response(message, response)
            await self.events.put((error, None))
        else:
            response = {"id": message["id"], "result": answer}
            await self.send(response)
            if self.server_response is not None:
                await self.server_response(message, response)

    def _handler_done(self, task):
        self.handlers.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.observed_failure = True
            self.events.put_nowait((task.exception(), None))

    async def _read(self):
        try:
            async for message in self.transport.read_messages():
                # Device -> parser -> consumer ownership is continuous. Capture
                # before publishing to another task or letting this yield end.
                lease = await self._retain(message, "frame")
                if "id" in message and "method" not in message:
                    pending = self.pending.pop(message["id"], None)
                    if pending is None:
                        if message["id"] in self.cancelled_requests:
                            # Terminal admission can cancel a waiting caller
                            # after its one request was sent. Reconcile only
                            # that original response, with no new submission.
                            self.cancelled_requests.remove(message["id"])
                            await self._finish(lease)
                            continue
                        raise NativeProtocolError("unexpected native response identity")
                    future, owner = pending
                    self._adopt(owner, lease)
                    if "error" in message:
                        future.set_exception(
                            NativeRequestRejected(
                                str(message["error"]), details=message["error"]
                            )
                        )
                    elif "result" in message:
                        future.set_result(message["result"])
                    else:
                        raise NativeProtocolError("native response has no result")
                elif "id" in message:
                    task = asyncio.create_task(self._answer(message, lease))
                    self.handlers.add(task)
                    task.add_done_callback(self._handler_done)
                elif isinstance(message.get("method"), str):
                    if self.notification is not None:

                        async def retain_echo():
                            echo_lease = await self._retain(message, "user-echo")

                            async def release():
                                await self._finish(echo_lease)

                            return release

                        consumed = await self.notification(message, retain_echo)
                        if consumed is True:
                            await self._finish(lease)
                            continue
                    await self.events.put((message, lease))
                else:
                    raise NativeProtocolError("invalid native notification")
            if not self.closed:
                raise NativeProtocolError("native stream ended before episode close")
        except BaseException as error:
            if not (self.closed and isinstance(error, asyncio.CancelledError)):
                self.observed_failure = True
            for future, _owner in self.pending.values():
                if not future.done():
                    future.set_exception(error)
            self.pending.clear()
            await self.events.put((error, None))

    async def send(self, value):
        # A fast native reply may arrive before write() returns. Only transfer
        # the frames already owned when this input began, never that new reply.
        previous = self.held.pop(asyncio.current_task(), set())
        await self.transport.write(json.dumps(value, ensure_ascii=False) + "\n")
        # write() returns after the provider's actual INPUT_QUEUED boundary.
        for lease in previous:
            await self._finish(lease)

    async def request(self, method, params, *, initial_input=False):
        self.serial += 1
        identity = self.serial
        future = asyncio.get_running_loop().create_future()
        self.pending[identity] = (future, asyncio.current_task())
        try:
            await self.send({"id": identity, "method": method, "params": params})
            if initial_input:
                await self.transport.initial_input_sent()
            # The controller's episode budget owns this wait. Native questions
            # and legitimate long tools do not acquire a second 90 s timeout.
            return await asyncio.shield(future)
        except BaseException:
            if self.pending.pop(identity, None) is not None:
                future.cancel()
                self.cancelled_requests.add(identity)
            raise

    async def event(self):
        await self.finish_current()
        value, lease = await self.events.get()
        self._adopt(asyncio.current_task(), lease)
        if isinstance(value, BaseException):
            raise value
        return value

    async def close(self, *, force=False):
        if self.shutdown_complete:
            return
        self.closed = True
        tasks = [*self.handlers, *([self.reader] if self.reader else [])]
        for task in tasks:
            if not task.done():
                task.cancel()
        # Stop the producer before joining a reader that may be finishing an
        # admitted output claim. Joining first can wait for the process whose
        # close was postponed by that very join.
        if force:
            await self.transport.close(force=True)
        else:
            await self.transport.close()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.leases.clear()
        self.held.clear()
        self.shutdown_complete = True
