"""The real native inbox must tolerate outbox creation/delivery reordering."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

from harbor_cua.native_user_input import NativeUserInput


async def test_native_cursor_never_skips_earlier_delayed_replies(tmp_path):
    submitted, cursors, accepted = [], [], set()
    ready = {2}
    messages = {
        i: {"message_id": f"message-{i}", "sequence": i, "text": f"Answer {i}"}
        for i in (1, 2)
    }

    async def source(cursor):
        cursors.append(cursor)
        return [messages[i] for i in sorted(ready - accepted) if i > cursor]

    async def submit(text, identity):
        submitted.append(identity)
        inbox.observe_echo(identity, text)

    async def acknowledge(identity, receipt):
        accepted.add(int(identity.rsplit("-", 1)[1]))
        if identity == "message-2":
            ready.add(1)
        else:
            inbox.close()
        return True

    inbox = NativeUserInput(
        environment=SimpleNamespace(
            pending_user_messages=source, acknowledge_native_user_message=acknowledge
        ),
        session_id=str(uuid4()),
        submit=submit,
        path=tmp_path / "input.jsonl",
    )
    inbox.active.set()
    await asyncio.wait_for(inbox.run(), 5)
    assert cursors == [0, 0]
    assert inbox.cursor == 2
    assert len(submitted) == len(set(submitted)) == 2
    assert accepted == {1, 2}
    rows = [json.loads(line) for line in inbox.path.read_text().splitlines()]
    ack = [row for row in rows if row["status"] == "source_acknowledged"]
    assert [(row["sequence"], row["contiguous_sequence"]) for row in ack] == [
        (2, 0),
        (1, 2),
    ]
