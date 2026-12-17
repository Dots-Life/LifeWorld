"""Ordinary product file transport with the same owner/App scope as GUI forms."""

import base64
import binascii
import json

FILE_TRANSFER_LIMIT = 10 * 1024 * 1024
# Base64 plus bounded filename/MIME metadata fits in the package RPC frame.
FILE_REQUEST_LIMIT = ((FILE_TRANSFER_LIMIT + 2) // 3) * 4 + 64 * 1024


def serve_file_api(handler, state, app_id, endpoint, *, post):
    if endpoint not in {"file-upload", "file-read"}:
        return False
    if not post:
        handler._404()
        return True
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= FILE_REQUEST_LIMIT:
            raise ValueError("File request exceeds the transfer limit")
        body = json.loads(handler.rfile.read(length))
        if type(body) is not dict:
            raise ValueError("Expected a JSON object")
        if endpoint == "file-upload":
            if set(body) != {"name", "mime", "content_base64"} or any(
                type(v) is not str for v in body.values()
            ):
                raise ValueError("Upload requires name, mime and content_base64")
            if (
                not body["name"]
                or any(c in body["name"] for c in "/\\\r\n")
                or body["name"] in {".", ".."}
            ):
                raise ValueError("Invalid filename")
            content = base64.b64decode(body["content_base64"], validate=True)
            if len(content) > FILE_TRANSFER_LIMIT:
                raise ValueError("File exceeds this client's transfer limit")
            result = state.documents.put(
                owner_id=state.persona_id,
                app_id=app_id,
                display_name=body["name"],
                mime=body["mime"],
                content=content,
                world_time=state.world.clock.iso(),
            )
        else:
            if set(body) != {"document_id"} or type(body["document_id"]) is not str:
                raise ValueError("Read requires document_id")
            result = state.documents.public_record(
                body["document_id"], owner_id=state.persona_id, app_id=app_id
            )
            raw = state.documents.read(
                body["document_id"], owner_id=state.persona_id, app_id=app_id
            )
            if len(raw) > FILE_TRANSFER_LIMIT:
                raise ValueError("File exceeds this client's transfer limit")
            result["content_base64"] = base64.b64encode(raw).decode()
    except (ValueError, binascii.Error, UnicodeError):
        handler._json({"error": "Invalid file request", "code": "invalid_file"}, 400)
        return True
    except (KeyError, PermissionError):
        handler._json({"error": "File unavailable", "code": "file_unavailable"}, 404)
        return True
    state._note_call("gui.file:" + app_id + "." + endpoint)
    state._save()
    handler._json(result)
    return True
