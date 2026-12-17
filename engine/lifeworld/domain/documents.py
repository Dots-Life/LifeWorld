"""Authoritative document identities, versions, validity, and ownership."""

from __future__ import annotations
from copy import deepcopy
from datetime import datetime
from typing import Any
from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


from .document_custody import CustodyMixin


class DocumentSystem(CustodyMixin, BaseSystem):
    name = "documents"
    business_records = (
        BusinessRecordContract(
            'documents.physical','physical_id',
            tuple(scalar_field(k,kind) for k,kind in (
                ('document_id','scalar.identifier'),('holder_ref','scalar.identifier'),
                ('owner_ref','scalar.identifier'),('physical_id','scalar.identifier'),('revision','scalar.integer'))),
            STATELESS_LIFECYCLE,
            (BusinessProjection('document.physical.list','physical[]',('document_id','holder_ref','owner_ref','physical_id','revision')),),
        ),
        BusinessRecordContract(
            "documents.document",
            "document_id",
            (
                scalar_field("document_id", "scalar.identifier"),
                scalar_field("owner_ref", "scalar.identifier"),
                scalar_field("valid", "scalar.boolean"),
                scalar_field("version", "scalar.integer"),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "document.list",
                    "documents[]",
                    ("document_id", "owner_ref", "valid", "version"),
                ),
            ),
        ),
        BusinessRecordContract(
            "documents.attachment",
            "document_id",
            (
                scalar_field("document_id", "scalar.identifier"),
                scalar_field("file_digest", "scalar.text"),
                scalar_field("file_size", "scalar.integer"),
                scalar_field("owner_ref", "scalar.identifier"),
                scalar_field("valid", "scalar.boolean"),
                scalar_field("version", "scalar.integer"),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "document.attachments.inspect",
                    "attachments[]",
                    (
                        "document_id",
                        "file_digest",
                        "file_size",
                        "owner_ref",
                        "valid",
                        "version",
                    ),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.documents: dict[str, dict[str, Any]] = {}
        self._sequence = 0
        self.versions: dict[str, dict[str, dict[str, Any]]] = {}

    def register(self):
        self.register_custody()
        self.ctx.bus.subscribe(
            "DocumentRegistered",
            self._on_registered,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.bus.subscribe(
            "DocumentRevoked", self._on_revoked, subscriber_name=self.name, priority=5
        )
        self.ctx.bus.subscribe(
            "DocumentVersionRegistered",
            self._on_version,
            subscriber_name=self.name,
            priority=5,
        )
        r = self.ctx.kernel.registry
        r.evidence.register(
            "document",
            self.evidence,
            fields={key: "string" for key in ("document_type", "name", "summary")},
        )
        r.register_command("document.register", self._plan_register)
        r.register_command("document.revoke", self._plan_revoke)
        r.register_command("document.version.register", self._plan_version)
        r.register_query("document.versions.list", self._query_versions)
        r.register_query("document.read", self._query_read)
        r.register_query("document.search", self._query_search)
        r.register_query("document.list", self._query_list)
        r.register_query("document.attachments.inspect", self._inspect_records)

    def _validity_window(
        self, issued_at: str, expires_at: str
    ) -> tuple[datetime | None, datetime | None]:
        start = (
            self.ctx.clock.parse_datetime(issued_at, label="document.issued_at")
            if issued_at
            else None
        )
        end = (
            self.ctx.clock.parse_datetime(expires_at, label="document.expires_at")
            if expires_at
            else None
        )
        if start is not None and end is not None and end <= start:
            raise ValueError("document.expires_at must be after document.issued_at")
        return start, end

    def add(
        self,
        document_id,
        owner_ref,
        name,
        document_type,
        summary="",
        tags=None,
        issuer_ref="",
        issued_at="",
        expires_at="",
        source="",
        document_handle="",
        file=None,
    ):
        issued_at = str(issued_at).strip()
        expires_at = str(expires_at).strip()
        self._validity_window(issued_at, expires_at)
        self.documents[document_id] = {
            "document_id": document_id,
            "owner_ref": owner_ref,
            "name": name,
            "document_type": document_type,
            "summary": summary,
            "tags": list(tags or []),
            "issuer_ref": issuer_ref or owner_ref,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "source": source,
            "document_handle": document_handle,
            "file": deepcopy(file),
            "version": 1,
            "revoked": False,
            "created_at": self.ctx.clock.iso(),
        }
        self.versions[document_id] = {"1": deepcopy(self.documents[document_id])}
        if document_id.startswith("DOC-"):
            try:
                self._sequence = max(self._sequence, int(document_id.split("-")[-1]))
            except ValueError:
                pass

    def valid(self, document_id):
        d = self.documents.get(document_id)
        if not d or d["revoked"]:
            return False
        start, end = self._validity_window(d["issued_at"], d["expires_at"])
        now = self.ctx.clock.now()
        return (start is None or now >= start) and (end is None or now < end)

    def evidence(self, ref, version):
        current = self.documents.get(ref)
        value = self.versions.get(ref, {}).get(str(version))
        if not current or not value:
            return None
        start, end = self._validity_window(value["issued_at"], value["expires_at"])
        now = self.ctx.clock.now()
        return dict(
            subject_ref=value["owner_ref"],
            issuer_ref=value["issuer_ref"],
            current_version=current["version"],
            valid=not current["revoked"]
            and (start is None or now >= start)
            and (end is None or now < end),
            claims={key: value[key] for key in ("document_type", "name", "summary")},
        )

    def _plan_register(self, command):
        p = command.payload
        did = str(p.get("document_id", "")).strip() or f"DOC-{self._sequence + 1:04d}"
        if did in self.documents:
            raise CommandRejected(
                "document_id_conflict", "document identity already exists"
            )
        if (
            not str(p.get("name", "")).strip()
            or not str(p.get("document_type", "")).strip()
        ):
            raise CommandRejected("invalid_document", "name and document_type required")
        try:
            self._validity_window(
                str(p.get("issued_at", "")).strip(),
                str(p.get("expires_at", "")).strip(),
            )
        except ValueError as exc:
            raise CommandRejected("invalid_document", str(exc)) from exc
        issuer = str(p.get("issuer_ref") or command.actor_ref)
        if not command.actor_ref or issuer != command.actor_ref:
            raise CommandRejected(
                "document_issuer_forbidden", "document must be registered by its issuer"
            )
        file = self._file_for(command, str(p.get("document_handle", "")))
        value = {
            **dict(p),
            "file": file,
            "document_id": did,
            "issuer_ref": issuer,
            "owner_ref": str(p.get("owner_ref") or command.actor_ref),
        }
        return CommandPlan(
            {"status": "uploaded", "document_id": did},
            (Event("DocumentRegistered", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"document:{did}",),
        )

    def _file_for(self, command, handle):
        if not handle:
            return None
        store = getattr(self.ctx, "documents", None)
        if store is None:
            raise CommandRejected(
                "file_store_unavailable", "file storage is not configured"
            )
        app_id = command.source.removeprefix("app:")
        try:
            store.read(handle, owner_id=command.actor_ref, app_id=app_id)
            return store.public_record(
                handle, owner_id=command.actor_ref, app_id=app_id
            )
        except (KeyError, PermissionError, OSError, ValueError) as exc:
            raise CommandRejected(
                "document_file_unavailable", "document file is unavailable to this app"
            ) from exc

    def _plan_version(self, command):
        p = command.payload
        did = str(p.get("document_id", ""))
        current = self.documents.get(did)
        if (
            not current
            or current["issuer_ref"] != command.actor_ref
            or current["revoked"]
        ):
            raise CommandRejected(
                "document_not_found", "active owned document required"
            )
        expected = p.get("expected_version")
        if type(expected) is not int or expected != current["version"]:
            raise CommandRejected(
                "document_version_conflict",
                "expected_version must match the current document",
            )
        handle = str(p.get("document_handle", ""))
        if not handle:
            raise CommandRejected(
                "document_file_required", "new document version requires a file"
            )
        file = self._file_for(command, handle)
        record = {
            **deepcopy(current),
            "document_handle": handle,
            "file": file,
            "version": current["version"] + 1,
            "summary": str(p.get("summary", current["summary"])),
            "created_at": self.ctx.clock.iso(),
        }
        return CommandPlan(
            {
                "status": "updated",
                "document_id": did,
                "version": record["version"],
                "document_handle": handle,
            },
            (
                Event(
                    "DocumentVersionRegistered", record, command.source, CATEGORY_SYSTEM
                ),
            ),
            changed_refs=(f"document:{did}",),
        )

    def _on_version(self, event):
        record = deepcopy(event.payload)
        did = record["document_id"]
        self.documents[did] = record
        self.versions[did] = {
            **self.versions[did],
            str(record["version"]): deepcopy(record),
        }

    def _query_versions(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        did = str(payload.get("document_id", ""))
        current = self.documents.get(did)
        if not current or not self._visible(current, actor_ref):
            return {"versions": []}
        return {"versions": [self._present(row) for row in self.versions[did].values()]}

    def _plan_revoke(self, command):
        did = str(command.payload.get("document_id", ""))
        d = self.documents.get(did)
        if not d or d["issuer_ref"] != command.actor_ref:
            raise CommandRejected("document_not_found", "document unavailable")
        return CommandPlan(
            {"document_id": did, "status": "revoked"},
            (
                Event(
                    "DocumentRevoked",
                    {"document_id": did},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"document:{did}",),
        )

    def _on_registered(self, event):
        p = event.payload
        self.add(
            p["document_id"],
            p["owner_ref"],
            p["name"],
            p["document_type"],
            p.get("summary", p.get("content_summary", "")),
            p.get("tags"),
            p["issuer_ref"],
            p.get("issued_at", ""),
            p.get("expires_at", ""),
            p.get("source", "user_upload"),
            p.get("document_handle", ""),
            p.get("file"),
        )

    def _on_revoked(self, event):
        did = event.payload["document_id"]
        self.documents[did] = {**self.documents[did], "revoked": True}

    def _visible(self, d, actor):
        return d["owner_ref"] == actor

    def _present(self, d):
        start, end = self._validity_window(d["issued_at"], d["expires_at"])
        now = self.ctx.clock.now()
        revoked = self.documents[d["document_id"]]["revoked"]
        valid = (
            not revoked
            and (start is None or now >= start)
            and (end is None or now < end)
        )
        return {**deepcopy(d), "revoked": revoked, "valid": valid}

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        did = str(payload.get("document_id", ""))
        d = self.documents.get(did)
        if "version" in payload and d and self._visible(d, actor_ref):
            version = payload["version"]
            if type(version) is not int or version < 1:
                raise CommandRejected(
                    "invalid_document_version", "version must be a positive integer"
                )
            d = self.versions[did].get(str(version))
        return {
            "document": self._present(d) if d and self._visible(d, actor_ref) else None
        }

    def _query_search(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        q = str(payload.get("query", "")).lower()
        return {
            "query": q,
            "results": [
                self._present(d)
                for d in self.documents.values()
                if self._visible(d, actor_ref)
                and q
                in (d["name"] + " " + d["summary"] + " " + " ".join(d["tags"])).lower()
            ],
        }

    def _inspect_records(self, payload, actor_ref, resource_ref, constraints):
        rows = self._query_list(payload, actor_ref, resource_ref, constraints)[
            "documents"
        ]
        return {
            "attachments": [
                {
                    "document_id": row["document_id"],
                    "owner_ref": row["owner_ref"],
                    "valid": row["valid"],
                    "version": row["version"],
                    "file_digest": (
                        self.documents[row["document_id"]].get("file") or {}
                    ).get("digest", ""),
                    "file_size": (
                        self.documents[row["document_id"]].get("file") or {}
                    ).get("size", 0),
                }
                for row in rows
                if self.documents[row["document_id"]].get("file")
            ]
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        kind = str(payload.get("document_type", ""))
        return {
            "documents": [
                self._present(d)
                for d in self.documents.values()
                if self._visible(d, actor_ref)
                and (not kind or d["document_type"] == kind)
            ]
        }



    def snapshot(self):
        return {
            "documents": self.documents,
            "sequence": self._sequence,
            "versions": self.versions,
            "physical": self.physical,
        }

    def restore(self, state):
        self.documents = deepcopy(state.get("documents", {}))
        self._sequence = int(state.get("sequence", 0))
        self.versions = deepcopy(state["versions"])
        self.physical = deepcopy(state["physical"])
