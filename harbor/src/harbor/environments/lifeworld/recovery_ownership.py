"""Small durable resource receipts; runtime evidence stays on the local spool."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile


def ledger_path(session_id):
    root = os.environ.get("LIFEWORLD_RESOURCE_LEDGER_ROOT")
    if not root:
        return None
    return (
        Path(root) / "nex" / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")
    )


def publish(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".ownership-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as target:
            json.dump(value, target)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


async def persist_ownership(session_id, record):
    path = ledger_path(session_id)
    if path is None:
        return
    value = {
        key: record.get(key)
        for key in (
            "lifeworld_carrier",
            "run_id",
            "state",
            "nex_sandbox_id",
            "workspace_id",
            "ttl_sec",
            "creation_receipt",
            "creation_reconciliation",
            "setup_failure",
        )
    }
    value["session_id"] = session_id
    if value["run_id"] != hashlib.sha256(session_id.encode()).hexdigest()[:24]:
        raise ValueError("durable resource receipt belongs to another Trial")
    # Allocation may only follow the committed intent. Cancellation joins the
    # owned write, so a delayed write cannot overwrite a newer deletion receipt.
    write = asyncio.create_task(asyncio.to_thread(publish, path, value))
    cancelled = False
    while not write.done():
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            cancelled = True
    write.result()
    if cancelled:
        raise asyncio.CancelledError
