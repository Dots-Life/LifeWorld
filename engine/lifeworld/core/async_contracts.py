"""Current closed record contracts for the core asynchronous lifecycle owner."""


def closed(properties):
    return dict(
        type="object",
        properties=properties,
        required=list(properties),
        additionalProperties=False,
    )


TEXT = {"type": "string"}
IDENTITY = {"type": "string", "minLength": 1}
SECOND = {"type": "integer", "minimum": 0}
INTERRUPT_SCHEMA = closed(
    {
        "kind": IDENTITY,
        "at_sec": SECOND,
        "prompt": IDENTITY,
        "accepts": {"type": "array", "items": IDENTITY},
        "delay_sec": SECOND,
        "satisfied": {"type": "boolean"},
        "notified": {"type": "boolean"},
    }
)
ACTION_SCHEMA = closed(
    {
        "ref": IDENTITY,
        "app_id": IDENTITY,
        "user_ref": IDENTITY,
        "description": IDENTITY,
        "submitted_at_sec": SECOND,
        "resolve_at_sec": SECOND,
        "resolve_payload": {"type": "object", "additionalProperties": True},
        "notify_on_resolve": {"type": "boolean"},
        "notification_text": TEXT,
        "status": {"type": "string", "enum": ["pending", "resolved", "cancelled"]},
        "result": {"type": ["object", "null"], "additionalProperties": True},
        "interrupt": {**INTERRUPT_SCHEMA, "type": ["object", "null"]},
        "depends_on": {"type": "array", "items": IDENTITY},
        "revision": SECOND,
    }
)

REQUEST_SCHEMAS = {
    "async.action.respond": closed(
        {
            "ref": IDENTITY,
            "app_id": IDENTITY,
            "token": TEXT,
            "result_updates": {"type": "object", "additionalProperties": True},
            "expected_revision": {"type": "integer", "minimum": 1},
        }
    ),
    "async.action.cancel": closed(
        {
            "ref": IDENTITY,
            "app_id": IDENTITY,
            "expected_revision": {"type": "integer", "minimum": 1},
        }
    ),
    "async.action.settle": closed(
        {"ref": IDENTITY, "expected_revision": {"type": "integer", "minimum": 1}}
    ),
}


# Package commands omit owner-maintained identities and lifecycle fields.
SUBMIT_SCHEMA = closed(
    {
        "ref": IDENTITY,
        "description": IDENTITY,
        "resolve_at_sec": SECOND,
        "resolve_payload": {"type": "object", "additionalProperties": True},
        "notify_on_resolve": {"type": "boolean"},
        "notification_text": TEXT,
        "interrupt": {
            **closed(
                {
                    key: INTERRUPT_SCHEMA["properties"][key]
                    for key in ("kind", "at_sec", "prompt", "accepts", "delay_sec")
                }
            ),
            "type": ["object", "null"],
        },
        "depends_on": {"type": "array", "items": IDENTITY},
    }
)
PUBLIC_REQUEST_SCHEMAS = {
    "async.request.submit": SUBMIT_SCHEMA,
    "async.request.respond": closed(
        {
            "ref": IDENTITY,
            "token": TEXT,
            "expected_revision": {"type": "integer", "minimum": 1},
        }
    ),
    "async.request.cancel": closed(
        {
            "ref": IDENTITY,
            "expected_revision": {"type": "integer", "minimum": 1},
        }
    ),
}
READ_SCHEMA = closed({"ref": IDENTITY})
PUBLIC_RESULT_SCHEMA = closed({"ref": IDENTITY, "status": IDENTITY})
PUBLIC_ACTION_SCHEMA = closed(
    {
        "ref": IDENTITY,
        "description": IDENTITY,
        "status": ACTION_SCHEMA["properties"]["status"],
        "submitted_at_sec": SECOND,
        "revision": SECOND,
        "result": ACTION_SCHEMA["properties"]["result"],
        "interrupt": {
            **closed({"kind": IDENTITY, "prompt": IDENTITY}),
            "type": ["object", "null"],
        },
    }
)
