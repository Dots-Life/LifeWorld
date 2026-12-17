"""An NPC reads an attachment only if it actually received it (item 6, MR5).

Content-free: one provider runtime with committed message/attachment records
and a scoped document store, instead of MR5's Q11/Q12 product packages.
"""

import hashlib
from types import SimpleNamespace

import pytest

from lifeworld.actors.model import ActorModelError
from lifeworld.actors.participant_files import ENVELOPE_KEY, SCHEMA, protected_file_result
from lifeworld.apps.document_store import ScopedDocumentStore

TEXT = "新柜体620元，保留墙面，周六上午安装。".encode()
TOOL = {"kind": "query", "capability": "message.attachment", "instance_id": "mail"}


def world(tmp_path, *, recipient="resident", delivered=True, tamper=None):
    store = ScopedDocumentStore(tmp_path / "files")
    document_id = store.put(
        owner_id="landlord",
        app_id="mail",
        display_name="说明.md",
        mime="text/markdown",
        content=TEXT,
        world_time="2026-11-02T09:00:00+08:00",
    )["document_id"]
    message = {
        "message_id": "m1",
        "sender_id": "landlord",
        "recipients": [recipient],
        "status": "delivered" if delivered else "pending",
        "sent_at": "2026-11-02T09:00:00+08:00",
        "delivered_at": "2026-11-02T09:00:01+08:00",
        "thread_id": "t1",
        "channel": "mail",
        "subject": "装配",
        "body": "见附件",
    }
    attachment = {
        "attachment_id": "a1",
        "message_id": "m1",
        "sender_id": "landlord",
        "recipient_ref": recipient,
        "status": message["status"],
        "sent_at": message["sent_at"],
        "delivered_at": message["delivered_at"],
        "document_id": document_id,
        "owner_id": "landlord",
        "filename": "说明.md",
        "mime": "text/markdown",
        "size": len(TEXT),
        "sha256": hashlib.sha256(TEXT).hexdigest(),
    }
    if tamper:
        attachment.update(tamper)
    runtime = SimpleNamespace(
        binding={"app_id": "mail"},
        state={"records": {
            "messages": {"m1": {"data": message}},
            "attachments": {"a1": {"data": attachment}},
        }},
    )
    canonical = {
        "m1:" + recipient: {
            "status": "delivered",
            "sender_ref": "landlord",
            "recipient_ref": recipient,
            "thread_id": "t1",
            "channel": "mail",
            "sent_at": message["sent_at"],
            "delivered_at": message["delivered_at"],
            "subject": "装配",
            "body": "见附件",
        }
    }
    systems = {
        "plugins": SimpleNamespace(instances={"mail": runtime}),
        "communication": SimpleNamespace(messages=canonical),
    }
    context = SimpleNamespace(get_system=systems.__getitem__, documents=store)
    provider_reply = {"data": {**attachment, "app_id": "mail", "digest": "sha256:" + attachment["sha256"]}}
    return context, provider_reply


def read(context, reply, actor_id="resident"):
    return protected_file_result(
        context,
        actor_id=actor_id,
        participant_id="npc:" + actor_id,
        tool_name="mail_attachment",
        tool=TOOL,
        arguments={"attachment_id": "a1"},
        result=reply,
    )


def test_actual_recipient_reads_the_committed_document(tmp_path):
    context, reply = world(tmp_path)
    envelope = read(context, reply)
    assert envelope["schema_id"] == SCHEMA and ENVELOPE_KEY
    assert envelope["viewer_id"] == "resident" and envelope["recipient_id"] == "resident"
    assert "620元" in envelope["content"]["content_text"]
    assert envelope["source"]["kind"] == "canonical_message_delivery"


def test_bystander_cannot_read_someone_elses_attachment(tmp_path):
    context, reply = world(tmp_path)
    with pytest.raises(ActorModelError, match="not_actually_received_by_viewer"):
        read(context, reply, actor_id="bystander")


def test_undelivered_attachment_is_not_readable(tmp_path):
    context, reply = world(tmp_path, delivered=False)
    with pytest.raises(ActorModelError, match="not_actually_received_by_viewer"):
        read(context, reply)


def test_provider_reply_must_match_the_committed_receipt(tmp_path):
    context, reply = world(tmp_path)
    reply["data"]["document_id"] = "someone-elses-document"
    with pytest.raises(ActorModelError, match="provider_reference_differs"):
        read(context, reply)


def test_document_bytes_must_match_the_delivery_record(tmp_path):
    context, reply = world(tmp_path, tamper={"size": len(TEXT) + 1})
    reply["data"]["size"] = len(TEXT) + 1
    with pytest.raises(ActorModelError, match="actual_document_differs"):
        read(context, reply)


def test_other_tools_are_untouched(tmp_path):
    context, reply = world(tmp_path)
    assert protected_file_result(
        context, actor_id="resident", participant_id="npc", tool_name="mail_list",
        tool={**TOOL, "capability": "message.list"}, arguments={}, result=reply,
    ) is None
