"""People, organizations, roles, and identity credentials."""

from __future__ import annotations
from copy import deepcopy
from datetime import datetime
from typing import Any
from ..core.base_system import BaseSystem
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class IdentitySystem(BaseSystem):
    name = "identity"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.subjects: dict[str, dict[str, Any]] = {}
        self.credentials: dict[str, dict[str, Any]] = {}

    def register(self):
        for event_type, handler in (
            ("IdentitySubjectRegistered", self._on_subject),
            ("IdentityCredentialIssued", self._on_credential),
            ("IdentityCredentialRevoked", self._on_revoked),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=4
            )
        registry = self.ctx.kernel.registry
        registry.evidence.register(
            "credential", self.evidence, fields={"credential_kind": "string"}
        )
        registry.register_command("identity.subject.register", self._plan_subject)
        registry.register_command("identity.credential.issue", self._plan_credential)
        registry.register_command("identity.credential.revoke", self._plan_revoke)
        registry.register_query("identity.subject.read", self._query_subject)
        registry.register_query("identity.credential.read", self._query_credential)
        registry.register_query("identity.credentials.list", self._query_credentials)
        registry.register_query(
            "identity.qualification.check", self._qualification_check
        )

    def subject(self, subject_id):
        """Detached identity fact for domain admission checks."""
        return deepcopy(self.subjects.get(subject_id))

    def add_subject(
        self, subject_id: str, name: str, kind: str = "person", **attributes
    ):
        self.subjects[subject_id] = {
            "subject_id": subject_id,
            "name": name,
            "kind": kind,
            "attributes": deepcopy(attributes),
            "active": True,
        }

    def _credential_window(
        self, valid_from: str, expires_at: str
    ) -> tuple[datetime | None, datetime | None]:
        start = (
            self.ctx.clock.parse_datetime(valid_from, label="identity.valid_from")
            if valid_from
            else None
        )
        end = (
            self.ctx.clock.parse_datetime(expires_at, label="identity.expires_at")
            if expires_at
            else None
        )
        if start is not None and end is not None and end <= start:
            raise ValueError("identity.expires_at must be after identity.valid_from")
        return start, end

    def issue_credential(
        self,
        credential_id: str,
        subject_id: str,
        kind: str,
        issuer_ref: str = "",
        valid_from: str = "",
        expires_at: str = "",
        attributes: dict[str, Any] | None = None,
    ):
        if subject_id not in self.subjects:
            raise KeyError(subject_id)
        valid_from = str(valid_from).strip()
        expires_at = str(expires_at).strip()
        self._credential_window(valid_from, expires_at)
        self.credentials[credential_id] = {
            "credential_id": credential_id,
            "subject_id": subject_id,
            "kind": kind,
            "issuer_ref": issuer_ref,
            "valid_from": valid_from,
            "expires_at": expires_at,
            "attributes": deepcopy(attributes or {}),
            "revoked": False,
        }

    def credential_valid(self, credential_id: str) -> bool:
        value = self.credentials.get(credential_id)
        if (
            not value
            or value["revoked"]
            or not self.subjects[value["subject_id"]]["active"]
        ):
            return False
        now = self.ctx.clock.now()
        start, end = self._credential_window(value["valid_from"], value["expires_at"])
        if start is not None and now < start:
            return False
        if end is not None and now >= end:
            return False
        return True

    def evidence(self, ref, version):
        value = self.credentials.get(ref)
        if not value or version != 1:
            return None
        return dict(
            subject_ref=value["subject_id"],
            issuer_ref=value["issuer_ref"],
            current_version=1,
            valid=self.credential_valid(ref),
            claims={"credential_kind": value["kind"]},
        )

    def _can_issue(self, actor, issuer, kind):
        return bool(
            actor
            and issuer
            and (
                actor == issuer
                or (
                    self.ctx.has_system("authority")
                    and self.ctx.get_system("authority").allows(
                        actor,
                        "identity.credential.issue",
                        "credential-kind:" + kind,
                        principal_ref=issuer,
                    )
                )
            )
        )

    def _plan_subject(self, command):
        p = command.payload
        subject_id = str(p.get("subject_id", "")).strip()
        if not subject_id or not str(p.get("name", "")).strip():
            raise CommandRejected("invalid_subject", "subject_id and name are required")
        return CommandPlan(
            {"subject_id": subject_id},
            (
                Event(
                    "IdentitySubjectRegistered",
                    dict(p),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            (),
            (f"identity:{subject_id}",),
        )

    def _plan_credential(self, command):
        p = command.payload
        cid = str(p.get("credential_id", "")).strip()
        sid = str(p.get("subject_id", "")).strip()
        if not cid or sid not in self.subjects or not str(p.get("kind", "")).strip():
            raise CommandRejected(
                "invalid_credential",
                "known subject, credential_id, and kind required",
            )
        if cid in self.credentials:
            raise CommandRejected(
                "credential_id_conflict", "credential identity already exists"
            )
        if not self._can_issue(command.actor_ref, p.get("issuer_ref", ""), p["kind"]):
            raise CommandRejected(
                "credential_forbidden", "issuer or its explicit delegate required"
            )
        try:
            self._credential_window(
                str(p.get("valid_from", "")).strip(),
                str(p.get("expires_at", "")).strip(),
            )
        except ValueError as exc:
            raise CommandRejected("invalid_credential", str(exc)) from exc
        return CommandPlan(
            {"credential_id": cid},
            (
                Event(
                    "IdentityCredentialIssued",
                    dict(p),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"credential:{cid}",),
        )

    def _plan_revoke(self, command):
        cid = str(command.payload.get("credential_id", ""))
        if cid not in self.credentials:
            raise CommandRejected("credential_not_found", "credential not found")
        credential = self.credentials[cid]
        if not self._can_issue(
            command.actor_ref, credential["issuer_ref"], credential["kind"]
        ):
            raise CommandRejected("credential_forbidden", "only the issuer may revoke")
        return CommandPlan(
            {"credential_id": cid, "status": "revoked"},
            (
                Event(
                    "IdentityCredentialRevoked",
                    {"credential_id": cid},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"credential:{cid}",),
        )

    def _on_subject(self, event):
        p = event.payload
        self.add_subject(
            p["subject_id"],
            p["name"],
            p.get("kind", "person"),
            **dict(p.get("attributes") or {}),
        )

    def _on_credential(self, event):
        p = event.payload
        self.issue_credential(
            p["credential_id"],
            p["subject_id"],
            p["kind"],
            p["issuer_ref"],
            p.get("valid_from", ""),
            p.get("expires_at", ""),
            p.get("attributes"),
        )

    def _on_revoked(self, event):
        self.credentials[event.payload["credential_id"]]["revoked"] = True

    def qualifies(self, subject, kind, issuers):
        return any(
            value["subject_id"] == subject
            and value["kind"] == kind
            and value["issuer_ref"] in issuers
            and self.credential_valid(key)
            for key, value in self.credentials.items()
        )

    def _qualification_check(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        from ..authoring.contracts import capability

        capability("identity.qualification.check", kind="query").validate_input(payload)
        subject, issuer = payload["subject_ref"], payload["issuer_ref"]
        allowed = actor_ref in {subject, issuer} or (
            self.ctx.has_system("authority")
            and self.ctx.get_system("authority").allows(
                actor_ref,
                "identity.qualification.check",
                "identity:" + subject,
                principal_ref=subject,
            )
        )
        if not allowed:
            return {"eligible": False, "reason": "forbidden"}
        value = self.credentials.get(payload["credential_id"])
        if not value:
            return {"eligible": False, "reason": "missing"}
        if (
            value["subject_id"] != subject
            or value["issuer_ref"] != issuer
            or value["kind"] != payload["kind"]
        ):
            return {"eligible": False, "reason": "mismatch"}
        valid = self.credential_valid(value["credential_id"])
        return {"eligible": valid, "reason": "eligible" if valid else "invalid"}

    def _query_subject(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        return {
            "subject": deepcopy(self.subjects.get(str(payload.get("subject_id", ""))))
        }

    def _query_credential(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        value = deepcopy(self.credentials.get(str(payload.get("credential_id", ""))))
        if value:
            value["valid"] = self.credential_valid(value["credential_id"])
        return {"credential": value}

    def _query_credentials(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        subject_id = str(payload.get("subject_id") or actor_ref)
        return {
            "credentials": [
                {**deepcopy(v), "valid": self.credential_valid(k)}
                for k, v in self.credentials.items()
                if v["subject_id"] == subject_id
            ]
        }

    def snapshot(self):
        return {"subjects": self.subjects, "credentials": self.credentials}

    def restore(self, state):
        self.subjects = deepcopy(state.get("subjects", {}))
        self.credentials = deepcopy(state.get("credentials", {}))
