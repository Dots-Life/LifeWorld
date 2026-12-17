"""Persistent callback outcomes and bounded retries on the World clock."""

from copy import deepcopy

from lifeworld.kernel.commands import CommandEnvelope, ScheduleRequest
from .context import PluginContext

MAX_ATTEMPTS = 5


def eligible(runtime, delivery, now):
    if delivery["key"] in runtime.state["processed"]:
        return False
    row = runtime.state["delivery_status"].get(delivery["key"])
    return row is None or (row["status"] == "retrying" and row["next_due_sec"] <= now)


def delivered(runtime, key):
    prior = runtime.state["delivery_status"].get(key, {})
    return dict(
        status="delivered",
        attempts=prior.get("attempts", 0) + 1,
        last_error=deepcopy(prior.get("last_error", {})),
        next_due_sec=None,
    )


def _write(runtime, key, row):
    def execute(transaction):
        context = PluginContext(runtime, transaction=transaction)
        context._apply_changes(
            [dict(path=["delivery_status", key], operation="set", value=row)]
        )
        if row["next_due_sec"] is not None:
            transaction.schedule(
                ScheduleRequest(
                    row["next_due_sec"],
                    CommandEnvelope(
                        "plugin.delivery.wake",
                        {"instance_id": runtime.instance_id},
                        source="system:plugins",
                    ),
                    owner_system="plugins",
                    dedupe_key=f"delivery:{runtime.instance_id}:{key}:{row['attempts']}",
                )
            )
        return {}

    result = runtime.world.kernel.execute_transaction(execute)
    runtime.world.kernel.ensure_healthy()
    if not result.ok:
        raise RuntimeError("Could not persist callback delivery status")


def failed(runtime, delivery, *, code, message, retryable=False, stalled_on=""):
    key = delivery["key"]
    attempts = runtime.state["delivery_status"].get(key, {}).get("attempts", 0) + 1
    retry = retryable and not stalled_on and attempts < MAX_ATTEMPTS
    _write(
        runtime,
        key,
        dict(
            status="stalled" if stalled_on else "retrying" if retry else "rejected",
            attempts=attempts,
            last_error=dict(
                code=code,
                message=message,
                **({"instance_id": stalled_on} if stalled_on else {}),
            ),
            next_due_sec=runtime.world.clock.seconds() + 30 * 2 ** (attempts - 1)
            if retry
            else None,
        ),
    )


def retry_delivery(runtime, key):
    """Control-side recovery of a recorded callback; no user-facing operation."""
    with runtime.world.kernel._write_lock:
        row = runtime.state["delivery_status"].get(key)
        if row is None or row["status"] not in {"rejected", "stalled"}:
            raise ValueError("Delivery is not awaiting explicit recovery")
        if not any(item["key"] == key for item in runtime.state["pending"]):
            raise ValueError("Delivery payload is missing")
        _write(
            runtime,
            key,
            {
                **row,
                "status": "retrying",
                "next_due_sec": runtime.world.clock.seconds(),
            },
        )


def validate_status(runtime, state):
    pending = {row["key"] for row in state["pending"]}
    for key, row in state["delivery_status"].items():
        if (
            set(row) != {"status", "attempts", "last_error", "next_due_sec"}
            or row["status"] not in {"retrying", "rejected", "stalled", "delivered"}
            or type(row["attempts"]) is not int
            or row["attempts"] < 1
            or type(row["last_error"]) is not dict
        ):
            raise ValueError("Invalid callback delivery status")
        if (row["status"] == "delivered") != (key in state["processed"]):
            raise ValueError("Delivery result disagrees with acknowledgement")
        if row["status"] != "delivered" and key not in pending:
            raise ValueError("Unfinished delivery has no payload")
        due = row["next_due_sec"]
        if row["status"] == "retrying":
            if type(due) is not int or due < 0:
                raise ValueError("Retrying delivery requires a World deadline")
        elif due is not None:
            raise ValueError("Only retrying deliveries can have a deadline")
