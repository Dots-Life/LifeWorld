"""CUA user notifications delivered through a harness's native input stream.

Writing a message is not acknowledgement. The native input echo, with the
original identity and bytes, is the acceptance fact recorded for its source.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid5


class NativeUserInput:
    def __init__(
        self,
        *,
        environment,
        session_id: str,
        submit,
        path: Path,
        native_message_id_factory=None,
        final_result_ends_episode=False,
    ):
        self.environment = environment
        self.final_result_ends_episode = final_result_ends_episode
        self.session_id = session_id
        self.submit = submit
        self.path = path
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("native input requires a session identity")
        self.native_message_id_factory = native_message_id_factory or (
            lambda identity: str(uuid5(UUID(self.session_id), identity))
        )
        self.active = asyncio.Event()
        self.closed = False
        self.cursor = 0
        self._acknowledged_sequences = set()
        self.pending = {}
        self.receipts = {}
        self._receipt_handoffs = {}
        self.submission_lock = asyncio.Lock()
        self.generation = 0
        self.echo_generation = 0

    def _record(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(value, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    async def submit_message(self, message):
        identity, sequence, text = (
            message.get("message_id"),
            message.get("sequence"),
            message.get("text"),
        )
        question_id = message.get("question_id")
        if (
            not isinstance(identity, str)
            or not identity
            or type(sequence) is not int
            or sequence <= 0
            or not isinstance(text, str)
            or not text.strip()
            or (
                question_id is not None
                and (not isinstance(question_id, str) or not question_id)
            )
        ):
            raise ValueError("invalid native user message")
        fingerprint = hashlib.sha256(
            json.dumps(
                [identity, sequence, text, question_id],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        if identity in self.receipts:
            previous = self.receipts[identity]
            if previous["digest"] != fingerprint:
                raise ValueError(
                    "user message identity changed after native acceptance"
                )
            return previous["receipt"]
        async with self.submission_lock:
            if self.closed or not self.active.is_set():
                return None
            native_id = self.native_message_id_factory(identity)
            if not isinstance(native_id, str) or not native_id:
                raise ValueError("native input requires a native message identity")
            if native_id in self.pending:
                raise RuntimeError(
                    "native user input has an uncertain prior submission"
                )
            # question_id is delivery metadata owned by the World journal. The
            # harness input is the user's text only; internal correlation IDs
            # must never become model-visible context.
            submitted_text = text
            self.generation += 1
            future = asyncio.get_running_loop().create_future()
            self.pending[native_id] = (submitted_text, self.generation, future)
            self._record(
                {
                    "message_id": identity,
                    "sequence": sequence,
                    **({"question_id": question_id} if question_id else {}),
                    "submitted_message_id": native_id,
                    "digest": fingerprint,
                    "status": "submitting",
                }
            )
            await self.submit(submitted_text, native_id)
        # The deadline belongs to the normal episode/controller budget.
        accepted_message_id, handoff = await future
        if handoff is not None:
            self._receipt_handoffs[identity] = handoff
        receipt = {
            "session_id": self.session_id,
            "native_message_id": accepted_message_id,
            "status": "native_accepted",
        }
        self.receipts[identity] = {"digest": fingerprint, "receipt": receipt}
        self._record(
            {
                "message_id": identity,
                "sequence": sequence,
                **({"question_id": question_id} if question_id else {}),
                "digest": fingerprint,
                **receipt,
            }
        )
        return receipt

    def observe_echo(self, native_id, text, *, accepted_message_id=None, handoff=None):
        pending = self.pending.get(native_id)
        if pending is None:
            return
        expected, generation, future = pending
        if text != expected:
            raise RuntimeError("native user echo does not match submitted content")
        accepted_message_id = (
            native_id if accepted_message_id is None else accepted_message_id
        )
        if not isinstance(accepted_message_id, str) or not accepted_message_id:
            raise RuntimeError("native echo omitted its accepted message identity")
        # The native stream preserves input ordering. A changed/missing echo
        # prevents a result from sealing the episode.
        if generation != self.echo_generation + 1:
            raise RuntimeError("native user echoes arrived out of order")
        self.echo_generation = generation
        self.pending.pop(native_id)
        if future.cancelled():
            return False
        future.set_result((accepted_message_id, handoff))
        return True

    async def finish_source_acceptance(self, message_id):
        handoff = self._receipt_handoffs.pop(message_id, None)
        if handoff is not None:
            await handoff()

    async def finish_turn(self, *, has_final_text: bool) -> bool:
        async with self.submission_lock:
            # Only a nonempty main-session delivery ends Life execution. Empty
            # results leave admission available for a later real user input.
            if self.final_result_ends_episode:
                if has_final_text:
                    self.close()
                else:
                    self.active.clear()
                return True
            if self.generation != self.echo_generation:
                return False
            self.active.clear()
            return True

    async def run(self):
        while not self.closed:
            await self.active.wait()
            if self.closed:
                return
            messages = await self.environment.pending_user_messages(self.cursor)
            if not isinstance(messages, list):
                raise ValueError("native user source did not return a message list")
            for message in messages:
                if message["sequence"] <= self.cursor:
                    raise ValueError("native user source sequence did not increase")
                receipt = await self.submit_message(message)
                if receipt is None:
                    break
                accepted = await self.environment.acknowledge_native_user_message(
                    message["message_id"], receipt
                )
                if accepted is not True:
                    raise RuntimeError(
                        "user source rejected the native acceptance receipt"
                    )
                # Sequence is creation order, not delivery order. A later
                # immediate message must not hide an earlier delayed reply.
                self._acknowledged_sequences.add(message["sequence"])
                while self.cursor + 1 in self._acknowledged_sequences:
                    self.cursor += 1
                    self._acknowledged_sequences.remove(self.cursor)
                self._record(
                    {
                        "message_id": message["message_id"],
                        "sequence": message["sequence"],
                        "contiguous_sequence": self.cursor,
                        "status": "source_acknowledged",
                    }
                )
                await self.finish_source_acceptance(message["message_id"])
            if not self.closed:
                # Polling can create a private remote exec per request. Human
                # followups do not need ten new control connections per second.
                await asyncio.sleep(1.0)

    def close(self):
        self.closed = True
        self.active.set()
