"""Resolve one actually received attachment after its provider authorized a read.

No cross-owner Files capability is given to a participant. The controller checks
its role-scoped query result against committed message/attachment records, then
reads only that referenced document into a protected native tool result.
"""

import base64
import json
from copy import deepcopy
from datetime import datetime
from hashlib import sha256

from ..apps.document_media import SCHEMA_ID, build_visual_evidence
from .model import ActorModelError
from .rpc_limits import MAX_PARTICIPANT_FILE_BYTES

SCHEMA = "lifeworld.participant-file-result.v1"
ENVELOPE_KEY = "_lifeworld_file_evidence"
MAX_RPC_FILE_BYTES = MAX_PARTICIPANT_FILE_BYTES


def _reject(detail):
    raise ActorModelError(
        "Participant attachment evidence unavailable: " + detail,
        code="participant_file_evidence_unavailable",
    )


def _record(runtime, table, key):
    try:
        return deepcopy(runtime.state["records"][table][key]["data"])
    except (KeyError, TypeError):
        _reject("committed_" + table + "_record_missing")


def _historical_source(context, runtime, message, attachment, content):
    seed = (
        runtime.binding.get("seed", {}).get("messages", {}).get(message["message_id"])
    )
    if type(seed) is not dict or seed != message or seed.get("status") != "delivered":
        _reject("not_an_immutable_opening_message")
    try:
        sent = datetime.fromisoformat(seed["sent_at"])
        current = datetime.fromisoformat(context.clock.iso())
        if sent.tzinfo is None or sent > current:
            _reject("historical_message_not_yet_available")
        matching = []
        for index, original in enumerate(seed.get("attachments", [])):
            identity = f"{message['message_id']}:attachment:{index}:{attachment['recipient_ref']}"
            if identity != attachment["attachment_id"]:
                continue
            actual = base64.b64decode(original["content_base64"], validate=True)
            if (
                actual != content
                or original["filename"] != attachment["filename"]
                or original.get("mime", "application/octet-stream")
                != attachment["mime"]
                or (
                    "sha256" in original
                    and original["sha256"] != sha256(actual).hexdigest()
                )
            ):
                _reject("historical_attachment_differs_from_immutable_seed")
            matching.append(index)
        if len(matching) != 1:
            _reject("historical_attachment_not_in_original_message")
    except (KeyError, TypeError, ValueError) as error:
        _reject("invalid_historical_attachment:" + type(error).__name__)
    return {
        "kind": "opening_seed_history",
        "sent_at": seed["sent_at"],
        "delivery_id": "",
        "completion_evidence": False,
    }


def protected_file_result(
    context, *, actor_id, participant_id, tool_name, tool, arguments, result
):
    if tool.get("kind") != "query" or tool.get("capability") != "message.attachment":
        return None
    instance_id = tool["instance_id"]
    runtime = context.get_system("plugins").instances[instance_id]
    attachment_id = arguments.get("attachment_id")
    attachment = _record(runtime, "attachments", attachment_id)
    message = _record(runtime, "messages", attachment["message_id"])
    if (
        attachment["attachment_id"] != attachment_id
        or attachment["status"] != "delivered"
        or message["status"] != "delivered"
        or attachment["message_id"] != message["message_id"]
        or attachment["sender_id"] != message["sender_id"]
        or attachment["sent_at"] != message["sent_at"]
        or attachment["delivered_at"] != message.get("delivered_at", "")
        or attachment["recipient_ref"] not in message["recipients"]
        or actor_id not in {attachment["sender_id"], attachment["recipient_ref"]}
    ):
        _reject("attachment_not_actually_received_by_viewer")
    app_id = runtime.binding.get("app_id") or instance_id
    data = result.get("data") if type(result) is dict else None
    expected = {
        **attachment,
        "app_id": app_id,
        "digest": "sha256:" + attachment["sha256"],
    }
    if data != expected:
        _reject("provider_reference_differs_from_committed_receipt")
    store = context.documents
    try:
        metadata = store.public_record(
            attachment["document_id"], owner_id=attachment["owner_id"], app_id=app_id
        )
        content = store.read(
            attachment["document_id"], owner_id=attachment["owner_id"], app_id=app_id
        )
    except (KeyError, PermissionError, OSError, ValueError) as error:
        _reject("scoped_document_unavailable:" + type(error).__name__)
    if (
        metadata["digest"] != "sha256:" + attachment["sha256"]
        or metadata["size"] != attachment["size"]
        or metadata["display_name"] != attachment["filename"]
        or metadata["mime"] != attachment["mime"]
    ):
        _reject("actual_document_differs_from_delivery_record")
    canonical_id = message["message_id"] + ":" + attachment["recipient_ref"]
    canonical = context.get_system("communication").messages.get(canonical_id)
    if canonical is not None:
        if (
            canonical["status"] not in {"delivered", "read"}
            or canonical["sender_ref"] != attachment["sender_id"]
            or canonical["recipient_ref"] != attachment["recipient_ref"]
            or canonical["thread_id"] != message["thread_id"]
            or canonical["channel"] != message["channel"]
            or canonical["sent_at"] != message["sent_at"]
            or canonical["delivered_at"] != message.get("delivered_at", "")
            or canonical["subject"] != message["subject"]
            or canonical["body"] != (message["body"].strip() or "发送了附件")
            or attachment["owner_id"] != attachment["sender_id"]
        ):
            _reject("canonical_delivery_or_document_owner_mismatch")
        source = {
            "kind": "canonical_message_delivery",
            "delivery_id": canonical_id,
            "sent_at": message["sent_at"],
            "completion_evidence": True,
        }
    else:
        source = _historical_source(context, runtime, message, attachment, content)
    try:
        extracted = store.evidence_records(
            owner_id=attachment["owner_id"],
            app_id=app_id,
            document_ids={attachment["document_id"]},
        )[0]
        document = {**metadata, "owner_id": attachment["owner_id"], "app_id": app_id}
        if (
            extracted["extraction_status"] == "extracted"
            or extracted["extraction_status"] == "empty"
            and extracted["extraction_format"] != "pdf"
        ) and not extracted.get("content_truncated"):
            visual = {
                "schema_id": SCHEMA_ID,
                "document_id": attachment["document_id"],
                "document_digest": metadata["digest"],
                "owner_id": attachment["owner_id"],
                "app_id": app_id,
                "status": "not_required",
                "detail": "complete_text_evidence",
                "images": [],
                "renderer": "",
            }
        else:
            visual = build_visual_evidence(content, document, extracted)
            if visual["status"] == "unavailable":
                _reject(visual["detail"])
    except ActorModelError:
        raise
    except (ValueError, OSError, KeyError, ImportError) as error:
        _reject("actual_content_not_readable:" + type(error).__name__)
    envelope = {
        "schema_id": SCHEMA,
        "participant_id": participant_id,
        "viewer_id": actor_id,
        "tool_name": tool_name,
        "capability": "message.attachment",
        "instance_id": instance_id,
        "attachment_id": attachment_id,
        "message_id": message["message_id"],
        "sender_id": attachment["sender_id"],
        "recipient_id": attachment["recipient_ref"],
        "document_id": attachment["document_id"],
        "document_owner_id": attachment["owner_id"],
        "document_app_id": app_id,
        "document_digest": metadata["digest"],
        "source": source,
        "content": {
            key: extracted[key]
            for key in (
                "content_text",
                "extraction_status",
                "extraction_format",
                "extraction_detail",
                "content_truncated",
            )
        },
        "visual_media": json.dumps(visual, ensure_ascii=False, separators=(",", ":")),
    }
    if len(json.dumps(envelope, ensure_ascii=False).encode()) > MAX_RPC_FILE_BYTES:
        _reject("participant_file_rpc_limit")
    return envelope
