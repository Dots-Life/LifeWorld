"""Explicit scripted harness tools for tests; never a formal runtime fallback."""

import json
from uuid import uuid4

from lifeworld.actors.participant_tools import tool_name


def context(request):
    return json.loads(request["input"])["context"]


def call(request, execute, capability, arguments, *, instance_id="", resource_ref=""):
    name = tool_name("command", capability, instance_id or "kernel")
    definition = next(row for row in request["tools"] if row["name"] == name)
    wrapped = not instance_id and "payload" in definition["input_schema"].get(
        "properties", {}
    )
    return execute(
        {
            "call_id": str(uuid4()),
            "native_id": str(uuid4()),
            "name": name,
            "arguments": {"resource_ref": resource_ref, "payload": arguments}
            if wrapped
            else arguments,
        }
    )


def finished(request, text=""):
    return {
        "text": text,
        "session_id": "explicit-scripted-participant",
        "turn_id": request["turn_id"],
    }


def send_reply(request, execute, text, subject=""):
    incoming = context(request)["current_trigger"]["payload"]
    return call(
        request,
        execute,
        "communication.message.send",
        {
            "thread_id": incoming["thread_id"],
            "recipient_ref": incoming["sender_ref"],
            "subject": subject,
            "body": text,
            "channel": incoming["channel"],
            "delivery_delay_sec": 1,
        },
        resource_ref="thread:" + incoming["thread_id"],
    )
