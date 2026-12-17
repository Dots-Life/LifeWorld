"""Engine-private byte store for files uploaded through realistic App GUIs."""

from __future__ import annotations

import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4
from lifeworld.core.identifiers import new_identifier
from .document_evidence import extract_document_text


class ScopedDocumentStore:
    """Persist bytes and expose only opaque, owner/App-scoped handles."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.blob_root = self.root / "blobs"
        self._lock = RLock()
        self.root.mkdir(parents=True, exist_ok=True)
        self.blob_root.mkdir(exist_ok=True)
        self.id_factory = None
        self._records: dict[str, dict[str, Any]] = {}
        self._deliveries: dict[str, dict[str, Any]] = {}
        self.revision = 0
        if (self.root / "index.json").exists():
            raise ValueError(
                "standalone document indexes are obsolete; rebuild the current World state"
            )

    def put(
        self,
        *,
        owner_id: str,
        app_id: str,
        display_name: str,
        mime: str,
        content: bytes,
        world_time: str,
    ) -> dict[str, Any]:
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (owner_id, app_id)
        ):
            raise ValueError("document owner and App are required")
        if (
            not isinstance(display_name, str)
            or not display_name.strip()
            or len(display_name) > 255
        ):
            raise ValueError("invalid document display name")
        if not isinstance(content, bytes) or not isinstance(mime, str) or not mime:
            raise ValueError("document requires bytes and a MIME type")
        if len(content) > 12 * 1024 * 1024:
            raise ValueError("document exceeds upload limit")
        digest = hashlib.sha256(content).hexdigest()
        document_id = "doc_" + (
            self.id_factory() if self.id_factory is not None else new_identifier()
        )
        record = {
            "document_id": document_id,
            "owner_id": owner_id,
            "app_id": app_id,
            "display_name": display_name,
            "mime": mime,
            "size": len(content),
            "digest": f"sha256:{digest}",
            "uploaded_at": world_time,
            "blob": digest,
        }
        with self._lock:
            blob_path = self.blob_root / digest
            if not blob_path.exists():
                temporary = self.blob_root / f".{digest}.{uuid4().hex}.tmp"
                with temporary.open("xb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, blob_path)
                directory = os.open(self.blob_root, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            if document_id in self._records:
                raise ValueError("document identity already exists")
            self._records[document_id] = record
            self.revision += 1
        return self.public_record(document_id, owner_id=owner_id, app_id=app_id)

    def public_record(
        self, document_id: str, *, owner_id: str, app_id: str
    ) -> dict[str, Any]:
        with self._lock:
            record = self._records.get(document_id)
            if record is None:
                raise KeyError(document_id)
            if record["owner_id"] != owner_id or record["app_id"] != app_id:
                raise PermissionError("document handle is outside this App scope")
            return {
                key: deepcopy(record[key])
                for key in (
                    "document_id",
                    "display_name",
                    "mime",
                    "size",
                    "digest",
                    "uploaded_at",
                )
            }

    def read(self, document_id: str, *, owner_id: str, app_id: str) -> bytes:
        with self._lock:
            record = self._records.get(document_id)
            if record is None:
                raise KeyError(document_id)
            if record["owner_id"] != owner_id or record["app_id"] != app_id:
                raise PermissionError("document handle is outside this App scope")
            content = (self.blob_root / record["blob"]).read_bytes()
            if (
                len(content) != record["size"]
                or hashlib.sha256(content).hexdigest() != record["blob"]
            ):
                raise ValueError("document bytes do not match their recorded digest")
            return content

    def evidence_records(self, *, owner_id: str, app_id: str, document_ids=None) -> list[dict[str, Any]]:
        """Trusted byte-derived file evidence at this committed cut.

        This is not an App or SDK capability. A verifier must select an exact
        owner and application scope; a package's claimed digest is insufficient.
        """
        with self._lock:
            result = []
            for identity, record in sorted(self._records.items()):
                if record["owner_id"] != owner_id or record["app_id"] != app_id:
                    continue
                if document_ids is not None and identity not in document_ids:
                    continue
                content = self.read(identity, owner_id=owner_id, app_id=app_id)
                extracted = extract_document_text(content, record["mime"], record["display_name"])
                result.append(
                    {
                        **self.public_record(
                            identity, owner_id=owner_id, app_id=app_id
                        ),
                        "owner_id": owner_id,
                        "app_id": app_id,
                        **extracted,
                    }
                )
            return result

    def evidence_metadata(self, *, owner_id: str, app_id: str):
        """Metadata preselection avoids parsing unrelated files in a media query."""
        with self._lock:
            return [
                {**self.public_record(key, owner_id=owner_id, app_id=app_id),
                 "owner_id": owner_id, "app_id": app_id}
                for key, record in sorted(self._records.items())
                if record["owner_id"] == owner_id and record["app_id"] == app_id
            ]

    def visual_evidence(self, document_id, *, owner_id, app_id, extracted):
        """Engine-private visual producer; absent from App/SDK file capabilities."""
        from .document_media import build_visual_evidence
        record = {**self.public_record(document_id, owner_id=owner_id, app_id=app_id),
                  "owner_id": owner_id, "app_id": app_id}
        content = self.read(document_id, owner_id=owner_id, app_id=app_id)
        return build_visual_evidence(content, record, extracted)

    def share(
        self,
        document_id: str,
        *,
        owner_id: str,
        app_id: str,
        target_app_id: str,
        world_time: str,
        delivery_id: str,
    ) -> dict[str, Any]:
        """Give the same owner an immutable file reference in another app.

        Sharing creates a new handle to the same content-addressed bytes; it
        does not mutate the source or widen the source handle's scope.
        """
        if not isinstance(delivery_id, str) or not delivery_id.strip():
            raise ValueError("file sharing requires a stable delivery identity")
        scope = [owner_id, app_id, document_id, target_app_id]
        identity = hashlib.sha256(
            json.dumps([owner_id, app_id, delivery_id]).encode()
        ).hexdigest()
        with self._lock:
            previous = self._deliveries.get(identity)
            if previous is not None:
                if previous["scope"] != scope:
                    raise ValueError(
                        "file delivery identity was reused for a different scope"
                    )
                return deepcopy(previous["response"])
            original = self.public_record(document_id, owner_id=owner_id, app_id=app_id)
            content = self.read(document_id, owner_id=owner_id, app_id=app_id)
            result = self.put(
                owner_id=owner_id,
                app_id=target_app_id,
                display_name=original["display_name"],
                mime=original["mime"],
                content=content,
                world_time=world_time,
            )
            response = {**result, "source_document_id": document_id}
            self._deliveries[identity] = {
                "delivery_id": delivery_id,
                "scope": scope,
                "response": response,
            }
            self.revision += 1
            return deepcopy(response)

    def snapshot(self) -> dict[str, Any]:
        """Metadata joins the same durable World cut as business/Actor receipts.

        Blobs are immutable and fsynced before publication. An uncommitted blob
        has no handle or ACL after recovery and cannot become a ghost upload.
        """
        with self._lock:
            return deepcopy({"records": self._records, "deliveries": self._deliveries})

    def transaction_checkpoint(self):
        """Keep staged handles private until their enclosing commit completes.

        Immutable blobs may remain unreferenced after abort. They have no handle
        or access grant and can be collected independently of business recovery.
        """
        self._lock.acquire()
        try:
            records = deepcopy(self._records)
            deliveries = deepcopy(self._deliveries)
            revision = self.revision
        except BaseException:
            self._lock.release()
            raise

        def restore():
            self._records = records
            self._deliveries = deliveries
            self.revision = revision

        return restore, self._lock.release

    def restore(self, state: dict[str, Any]) -> None:
        if type(state) is not dict or set(state) != {"records", "deliveries"}:
            raise ValueError("invalid current document owner state")
        records, deliveries = state["records"], state["deliveries"]
        if type(records) is not dict or type(deliveries) is not dict:
            raise ValueError("invalid document records or delivery receipts")
        for identity, record in records.items():
            if (
                type(record) is not dict
                or set(record)
                != {
                    "document_id",
                    "owner_id",
                    "app_id",
                    "display_name",
                    "mime",
                    "size",
                    "digest",
                    "uploaded_at",
                    "blob",
                }
                or record["document_id"] != identity
            ):
                raise ValueError("invalid document record")
            digest = record["blob"]
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise ValueError("invalid document blob digest")
            content = (self.blob_root / digest).read_bytes()
            if (
                len(content) != record["size"]
                or hashlib.sha256(content).hexdigest() != digest
                or record["digest"] != "sha256:" + digest
            ):
                raise ValueError(
                    "document recovery bytes differ from the committed cut"
                )
        for identity, receipt in deliveries.items():
            if (
                type(receipt) is not dict
                or set(receipt) != {"delivery_id", "scope", "response"}
                or type(receipt["scope"]) is not list
                or len(receipt["scope"]) != 4
            ):
                raise ValueError("invalid file delivery receipt")
            owner, source_app, source, target_app = receipt["scope"]
            if (
                not isinstance(receipt["delivery_id"], str)
                or not receipt["delivery_id"].strip()
                or any(
                    not isinstance(value, str) or not value
                    for value in receipt["scope"]
                )
            ):
                raise ValueError("invalid file delivery identity or scope")
            if (
                identity
                != hashlib.sha256(
                    json.dumps([owner, source_app, receipt["delivery_id"]]).encode()
                ).hexdigest()
            ):
                raise ValueError("invalid file delivery receipt identity")
            if type(receipt["response"]) is not dict:
                raise ValueError("invalid file delivery response")
            target = records[receipt["response"]["document_id"]]
            expected_response = {
                key: target[key]
                for key in (
                    "document_id",
                    "display_name",
                    "mime",
                    "size",
                    "digest",
                    "uploaded_at",
                )
            }
            expected_response["source_document_id"] = source
            if receipt["response"] != expected_response:
                raise ValueError(
                    "file delivery response differs from its committed document"
                )
            original = records[source]
            if (
                original["owner_id"],
                original["app_id"],
                target["owner_id"],
                target["app_id"],
                target["digest"],
            ) != (owner, source_app, owner, target_app, original["digest"]):
                raise ValueError("file delivery receipt disagrees with its scope")
        with self._lock:
            self._records, self._deliveries = deepcopy(records), deepcopy(deliveries)
            self.revision += 1
