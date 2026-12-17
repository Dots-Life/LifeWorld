"""User-device actions behind trusted Actor execution, with committed receipts."""

from __future__ import annotations

from copy import deepcopy
import base64
import hashlib
import hmac
import json
from pathlib import Path

from .authentication import AuthenticationService, origin, totp
from .signatures import canonical, sign, verify
from .vault import CredentialVault


class PersonalDevices:
    def __init__(self, *, root: Path, documents, clock):
        self._vault = CredentialVault(root)
        self.documents, self.clock = documents, clock
        self.identities = {}
        self.receipts = {}
        # I-18 C: durable record of the user's own browser sign-ins, by App.
        self.site_sessions = {}
        self.authentication = AuthenticationService(
            self._vault, epoch_unix_sec=int(clock.epoch.timestamp())
        )

    def register_user(self, owner: str):
        """Explicit assembly/device-enrollment operation, never a product tool."""
        public_key = self._vault.register_signing_identity(owner)
        self.identities[owner] = {"public_key": public_key}

    def enroll_account(
        self,
        *,
        owner: str,
        app_origin: str,
        account: str,
        password: bytes,
        otp_secret: bytes | None = None,
    ):
        app_origin = origin(app_origin)
        key = self.authentication.account_key(app_origin, account)
        self._vault.provision(owner, key + ":password", password)
        if otp_secret is not None:
            self._vault.provision(owner, key + ":otp", otp_secret)
        self.authentication.enroll(
            owner_id=owner,
            app_origin=app_origin,
            account=account,
            password=password,
            public_key=self.identities[owner]["public_key"],
            otp_secret=otp_secret,
        )
        # Account possession is explicit even when the authenticator key is
        # shared by the user's enrolled identities.
        self._vault.provision(owner, key + ":account", b"enrolled")

    def inspect(self, owner: str):
        if owner not in self.identities:
            raise PermissionError("user device is not enrolled")
        return {"identity": deepcopy(self.identities[owner])}

    def perform(
        self,
        *,
        owner: str,
        app_id: str,
        request_id: str,
        operation: str,
        payload: dict,
        before_write=lambda: None,
        declaration=None,
        verify_evidence=None,
    ):
        if owner not in self.identities or not app_id or not request_id:
            raise PermissionError(
                "personal action requires an enrolled user and identified request"
            )
        request = {
            "owner": owner,
            "app_id": app_id,
            "request_id": request_id,
            "operation": operation,
            "payload": payload,
        }
        digest = hashlib.sha256(canonical(request)).hexdigest()
        identity = hashlib.sha256(
            canonical({k: request[k] for k in ("owner", "app_id", "request_id")})
        ).hexdigest()
        previous = self.receipts.get(identity)
        if previous is not None:
            if previous["digest"] != digest:
                raise ValueError(
                    "personal request identity reused with different approved terms"
                )
            return deepcopy(previous["response"])
        operations = {
            "sign_document": self._sign_document,
            "authenticate": self._authenticate,
            "scan_authentication": self._scan_authentication,
            "site_login": self._site_login,
        }
        if type(payload) is not dict:
            raise ValueError("unsupported personal-device operation")
        if operation == "offline_transaction":
            from .offline import perform_offline

            result = perform_offline(
                self,
                owner,
                app_id,
                request_id,
                payload,
                before_write,
                declaration=declaration,
                verify_evidence=verify_evidence,
            )
        elif operation not in operations:
            raise ValueError("unsupported personal-device operation")
        else:
            result = operations[operation](
                owner, app_id, request_id, payload, before_write
            )
        before_write()
        self.receipts[identity] = {
            "request": deepcopy(request),
            "digest": digest,
            "response": deepcopy(result),
        }
        return result

    @staticmethod
    def _fields(payload, fields):
        if set(payload) != set(fields):
            raise ValueError("personal operation has invalid fields")

    def _sign_document(self, owner, app_id, request_id, payload, before_write):
        self._fields(payload, {"document_id", "expected_digest", "purpose"})
        record = self.documents.public_record(
            payload["document_id"], owner_id=owner, app_id=app_id
        )
        if (
            record["digest"] != payload["expected_digest"]
            or not isinstance(payload["purpose"], str)
            or not payload["purpose"].strip()
        ):
            raise ValueError(
                "document bytes differ from the user's approved version or purpose is missing"
            )
        content = self.documents.read(
            payload["document_id"], owner_id=owner, app_id=app_id
        )
        context = {
            "app_id": app_id,
            "document_id": record["document_id"],
            "purpose": payload["purpose"],
            "signed_at": self.clock.iso(),
            "request_id": request_id,
        }
        raw = sign(self._vault, owner, content, context)
        before_write()
        signature = self.documents.put(
            owner_id=owner,
            app_id=app_id,
            display_name=record["display_name"][:240] + ".sig.json",
            mime="application/json",
            content=raw,
            world_time=self.clock.iso(),
        )
        return {
            "document": record,
            "signature": signature,
            "context": context,
            "signer": owner,
            "public_key": self.identities[owner]["public_key"],
        }

    def _authenticate(self, owner, app_id, request_id, payload, before_write):
        self._fields(payload, {"challenge_id", "approved_terms"})
        terms = payload["approved_terms"]
        challenge = self.authentication.inspect(
            payload["challenge_id"], now=self.clock.seconds()
        )
        expected = {
            k: challenge[k]
            for k in ("origin", "account", "scopes", "method", "nonce", "expires_at")
        }
        if terms != expected:
            raise ValueError("authentication request changed after approval")
        self.authentication.require_app(app_id, terms["origin"], terms["scopes"])
        key = self.authentication.account_key(terms["origin"], terms["account"])
        self._vault.read(owner, key + ":account")
        if terms["method"] == "passkey":
            proof = {
                "signature": self._vault.signing_key(owner).sign(
                    canonical({"challenge_id": payload["challenge_id"], **terms})
                )
            }
        else:
            proof = {"password": self._vault.read(owner, key + ":password")}
            if terms["method"] == "password_otp":
                proof["otp"] = totp(
                    self._vault.read(owner, key + ":otp"),
                    int(self.clock.now().timestamp()),
                )
        before_write()
        return self.authentication.submit(
            payload["challenge_id"],
            approved_terms=terms,
            proof=proof,
            now=self.clock.seconds(),
        )

    def _scan_authentication(self, owner, app_id, request_id, payload, before_write):
        self._fields(payload, {"image_document_id", "approved_terms", "challenge_id"})
        # User-side phone gestures are abstracted. The visible image must still
        # be the exact product artifact issued for this approved request.
        challenge = self.authentication.inspect(
            payload["challenge_id"], now=self.clock.seconds()
        )
        record = self.documents.public_record(
            payload["image_document_id"], owner_id=owner, app_id=app_id
        )
        self.documents.read(payload["image_document_id"], owner_id=owner, app_id=app_id)
        if challenge["qr_document"] != {
            "document_id": record["document_id"],
            "digest": record["digest"],
            "app_id": app_id,
            "owner_id": owner,
        }:
            raise ValueError(
                "QR image differs from the product's authorization request"
            )
        return self._authenticate(
            owner,
            app_id,
            request_id,
            {k: payload[k] for k in ("challenge_id", "approved_terms")},
            before_write,
        )

    def _site_login(self, owner, app_id, request_id, payload, before_write):
        """The user signs in on their own computer's browser (I-18 C).

        Slider, password and SMS steps are abstracted; the caller has already
        applied the site's business rules. The receipt is the durable fact.
        """
        from .validation import text

        self._fields(payload, {"app_id", "purpose", "tier"})
        if payload["app_id"] != app_id:
            raise ValueError("site sign-in names a different App")
        for key in ("purpose", "tier"):
            text(payload[key])
        result = {
            "app_id": app_id,
            "logged_in": True,
            "tier": payload["tier"],
            "purpose": payload["purpose"],
            "granted_at": self.clock.iso(),
        }
        before_write()
        self.site_sessions[app_id] = {
            "owner": owner,
            "request_id": request_id,
            **{key: result[key] for key in ("tier", "purpose", "granted_at")},
        }
        return result

    def snapshot(self):
        return deepcopy(
            {
                "identities": self.identities,
                "receipts": self.receipts,
                "authentication": self.authentication.snapshot(),
                "site_sessions": self.site_sessions,
            }
        )

    def restore(self, state):
        from .validation import fields, text, digest

        base_fields = {"identities", "receipts", "authentication"}
        if set(state) == base_fields:
            # Snapshots written before I-18 have no site sign-in records.
            state = {**state, "site_sessions": {}}
        fields(state, base_fields | {"site_sessions"})
        if type(state["identities"]) is not dict or type(state["receipts"]) is not dict:
            raise ValueError("invalid personal-device owner state")
        for owner, identity in state["identities"].items():
            text(owner)
            if identity != {"public_key": self._vault.public_key(owner)}:
                raise ValueError(
                    "personal-device vault differs from the committed identity"
                )
        authentication = AuthenticationService(
            self._vault, epoch_unix_sec=self.authentication.epoch_unix_sec
        )
        authentication.restore(state["authentication"])
        for challenge in authentication.challenges.values():
            linked = challenge["qr_document"]
            if linked is not None:
                record = self.documents.public_record(
                    linked["document_id"],
                    owner_id=linked["owner_id"],
                    app_id=linked["app_id"],
                )
                if (
                    record["digest"] != linked["digest"]
                    or record["mime"] != "image/png"
                ):
                    raise ValueError(
                        "authentication QR differs from its committed image"
                    )
        public_keys = {row["public_key"] for row in state["identities"].values()}
        if any(
            row["public_key"] not in public_keys
            or row["owner_id"] not in state["identities"]
            or row["public_key"] != state["identities"][row["owner_id"]]["public_key"]
            for row in authentication.accounts.values()
        ):
            raise ValueError(
                "authentication account belongs to an unknown personal device"
            )
        for key, account in authentication.accounts.items():
            owner = account["owner_id"]
            app_origin, account_name = json.loads(key)
            verifier = json.loads(
                self._vault.read("relying-party:" + app_origin, account_name)
            )
            if self._vault.read(owner, key + ":account") != b"enrolled":
                raise ValueError("personal device account enrollment is incomplete")
            password = self._vault.read(owner, key + ":password")
            derived = hashlib.pbkdf2_hmac(
                "sha256", password, bytes.fromhex(verifier["salt"]), 200_000
            ).hex()
            if not hmac.compare_digest(derived, verifier["password_hash"]):
                raise ValueError(
                    "personal device password differs from the registered account"
                )
            if account["otp_enrolled"]:
                otp = self._vault.read(owner, key + ":otp")
                if not hmac.compare_digest(
                    otp, base64.b64decode(verifier["otp_secret"], validate=True)
                ):
                    raise ValueError(
                        "personal device second factor differs from the registered account"
                    )
            elif self._vault.contains(owner, key + ":otp"):
                raise ValueError("personal device has an unregistered second factor")
        for identity, receipt in state["receipts"].items():
            digest(identity)
            fields(receipt, {"request", "digest", "response"})
            request, response = receipt["request"], receipt["response"]
            fields(request, {"owner", "app_id", "request_id", "operation", "payload"})
            for key in ("owner", "app_id", "request_id"):
                text(request[key])
            owner, app_id, payload = (
                request["owner"],
                request["app_id"],
                request["payload"],
            )
            if owner not in state["identities"] or type(payload) is not dict:
                raise ValueError("personal receipt belongs to an unknown device")
            if (
                identity
                != hashlib.sha256(
                    canonical(
                        {k: request[k] for k in ("owner", "app_id", "request_id")}
                    )
                ).hexdigest()
                or receipt["digest"] != hashlib.sha256(canonical(request)).hexdigest()
            ):
                raise ValueError("personal receipt differs from its approved request")
            if request["operation"] == "sign_document":
                fields(payload, {"document_id", "expected_digest", "purpose"})
                fields(
                    response,
                    {"document", "signature", "context", "signer", "public_key"},
                )
                document = self.documents.public_record(
                    payload["document_id"], owner_id=owner, app_id=app_id
                )
                signature = self.documents.public_record(
                    response["signature"]["document_id"], owner_id=owner, app_id=app_id
                )
                context = response["context"]
                fields(
                    context,
                    {"app_id", "document_id", "purpose", "signed_at", "request_id"},
                )
                if (
                    response["document"] != document
                    or response["signature"] != signature
                    or document["digest"] != payload["expected_digest"]
                    or context
                    != {
                        "app_id": app_id,
                        "document_id": document["document_id"],
                        "purpose": payload["purpose"],
                        "signed_at": signature["uploaded_at"],
                        "request_id": request["request_id"],
                    }
                    or response["signer"] != owner
                    or response["public_key"]
                    != state["identities"][owner]["public_key"]
                ):
                    raise ValueError(
                        "signature receipt differs from its document or signer"
                    )
                if not verify(
                    self.documents.read(
                        document["document_id"], owner_id=owner, app_id=app_id
                    ),
                    self.documents.read(
                        signature["document_id"], owner_id=owner, app_id=app_id
                    ),
                    public_key=response["public_key"],
                    owner=owner,
                    context=context,
                ):
                    raise ValueError("personal receipt signature is invalid")
            elif request["operation"] in {"authenticate", "scan_authentication"}:
                expected = {"challenge_id", "approved_terms"}
                if request["operation"] == "scan_authentication":
                    expected.add("image_document_id")
                fields(payload, expected)
                challenge = authentication.challenges.get(payload["challenge_id"])
                if challenge is None or payload["approved_terms"] != {
                    k: challenge[k]
                    for k in (
                        "origin",
                        "account",
                        "scopes",
                        "method",
                        "nonce",
                        "expires_at",
                    )
                }:
                    raise ValueError(
                        "personal receipt has no matching authentication challenge"
                    )
                if request["operation"] == "scan_authentication":
                    linked = challenge["qr_document"]
                    if (
                        linked is None
                        or linked["document_id"] != payload["image_document_id"]
                        or linked["owner_id"] != owner
                        or linked["app_id"] != app_id
                    ):
                        raise ValueError(
                            "personal scan receipt differs from its product QR image"
                        )
                authentication.require_app(
                    app_id, challenge["origin"], challenge["scopes"]
                )
                self._vault.read(
                    owner,
                    authentication.account_key(
                        challenge["origin"], challenge["account"]
                    )
                    + ":account",
                )
                if (
                    type(response) is not dict
                    or type(response.get("authenticated")) is not bool
                ):
                    raise ValueError("invalid personal authentication receipt")
                if response["authenticated"]:
                    matches = [
                        row
                        for row in authentication.sessions.values()
                        if row["challenge_id"] == payload["challenge_id"]
                    ]
                    if len(matches) != 1 or response != {
                        "authenticated": True,
                        **matches[0],
                    }:
                        raise ValueError(
                            "personal authentication receipt has no issued session"
                        )
                else:
                    fields(response, {"authenticated", "error"})
                    text(response["error"])
            elif request["operation"] == "offline_transaction":
                from .offline import validate_receipt

                validate_receipt(
                    self,
                    owner,
                    app_id,
                    request["request_id"],
                    payload,
                    response,
                    public_key=state["identities"][owner]["public_key"],
                )
            elif request["operation"] == "site_login":
                fields(payload, {"app_id", "purpose", "tier"})
                fields(
                    response, {"app_id", "logged_in", "tier", "purpose", "granted_at"}
                )
                if (
                    payload["app_id"] != app_id
                    or response["app_id"] != app_id
                    or response["logged_in"] is not True
                    or response["tier"] != payload["tier"]
                    or response["purpose"] != payload["purpose"]
                ):
                    raise ValueError("site sign-in receipt differs from its request")
            else:
                raise ValueError("unknown personal-device receipt operation")
        sessions = state["site_sessions"]
        if type(sessions) is not dict:
            raise ValueError("invalid personal-device site sign-ins")
        signed_in = {
            (row["request"]["app_id"], row["request"]["request_id"])
            for row in state["receipts"].values()
            if row["request"]["operation"] == "site_login"
        }
        for app_id, row in sessions.items():
            fields(row, {"owner", "request_id", "tier", "purpose", "granted_at"})
            if (
                row["owner"] not in state["identities"]
                or (app_id, row["request_id"]) not in signed_in
            ):
                raise ValueError("site sign-in has no committed device receipt")
        self.authentication = authentication
        self.identities, self.receipts = (
            deepcopy(state["identities"]),
            deepcopy(state["receipts"]),
        )
        self.site_sessions = deepcopy(sessions)
