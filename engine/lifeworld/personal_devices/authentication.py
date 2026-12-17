"""Relying-party authentication, independent of the user's credential vault.

These are internal product services. Apps expose their own login/approval UI;
no authentication operation is installed as an Agent tool.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import hmac
import json
import secrets
import struct
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .signatures import canonical


class AuthenticationRejected(ValueError):
    pass


def origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("authentication requires an exact HTTPS relying-party origin")
    return f"https://{parsed.netloc.lower()}"


def totp(secret: bytes, unix_seconds: int) -> str:
    digest = hmac.new(
        secret, struct.pack(">Q", unix_seconds // 30), hashlib.sha1
    ).digest()
    offset = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


class AuthenticationService:
    """Each RP owns enrolled verifiers, challenges, and limited sessions."""

    def __init__(self, vault, *, epoch_unix_sec: int):
        self._vault = vault
        self.epoch_unix_sec = epoch_unix_sec
        self.relying_parties = {}
        self.accounts = {}
        self.challenges = {}
        self.sessions = {}
        self.failures = {}

    def register_relying_party(
        self, *, app_id: str, app_origin: str, scopes: list[str]
    ):
        app_origin = origin(app_origin)
        if (
            not app_id
            or not scopes
            or any(not isinstance(s, str) or not s for s in scopes)
        ):
            raise ValueError(
                "relying party requires an installed app identity and scopes"
            )
        record = {"origin": app_origin, "scopes": sorted(set(scopes))}
        if app_id in self.relying_parties and self.relying_parties[app_id] != record:
            raise ValueError("relying party already registered with different terms")
        if any(
            key != app_id and row["origin"] == app_origin
            for key, row in self.relying_parties.items()
        ):
            raise ValueError("relying-party origin already belongs to another app")
        self.relying_parties[app_id] = record

    def require_app(self, app_id: str, app_origin: str, scopes: list[str]):
        if type(scopes) is not list or any(
            not isinstance(scope, str) or not scope for scope in scopes
        ):
            raise AuthenticationRejected(
                "authentication scopes must be explicit strings"
            )
        rp = self.relying_parties.get(app_id)
        if (
            rp is None
            or rp["origin"] != origin(app_origin)
            or not set(scopes) <= set(rp["scopes"])
        ):
            raise AuthenticationRejected(
                "requested authentication is outside this app's registered origin or scopes"
            )

    @staticmethod
    def account_key(app_origin, account):
        return json.dumps([origin(app_origin), account], separators=(",", ":"))

    def enroll(
        self,
        *,
        owner_id: str,
        app_origin: str,
        account: str,
        password: bytes,
        public_key: str,
        otp_secret: bytes | None,
    ):
        key = self.account_key(app_origin, account)
        if not account or not password or key in self.accounts:
            raise ValueError("account enrollment requires a new identity and password")
        salt = secrets.token_bytes(16)
        # The RP stores password verifiers. TOTP requires a shared RP secret;
        # this private owner state is never a product/model observation.
        verifier = {
            "salt": salt.hex(),
            "password_hash": hashlib.pbkdf2_hmac(
                "sha256", password, salt, 200_000
            ).hex(),
            "otp_secret": base64.b64encode(otp_secret).decode("ascii")
            if otp_secret
            else None,
        }
        self._vault.provision(
            "relying-party:" + origin(app_origin), account, canonical(verifier)
        )
        self.accounts[key] = {
            "owner_id": owner_id,
            "public_key": public_key,
            "otp_enrolled": otp_secret is not None,
        }

    def begin(
        self,
        *,
        app_id: str,
        app_origin: str,
        account: str,
        scopes: list[str],
        method: str,
        now: int,
        lifetime: int = 120,
    ):
        app_origin = origin(app_origin)
        self.require_app(app_id, app_origin, scopes)
        key = self.account_key(app_origin, account)
        if key not in self.accounts or method not in {
            "password",
            "password_otp",
            "passkey",
        }:
            raise AuthenticationRejected("account or authentication method unavailable")
        if method == "password_otp" and not self.accounts[key]["otp_enrolled"]:
            raise AuthenticationRejected("the account has no enrolled second factor")
        if (
            type(now) is not int
            or type(lifetime) is not int
            or not 1 <= lifetime <= 600
            or not scopes
            or len(set(scopes)) != len(scopes)
            or any(not isinstance(s, str) or not s for s in scopes)
        ):
            raise ValueError("invalid authentication terms")
        failure = self.failures.get(key)
        if failure is not None and now < failure["locked_until"]:
            raise AuthenticationRejected("account authentication is temporarily locked")
        identity = secrets.token_urlsafe(24)
        self.challenges[identity] = {
            "origin": app_origin,
            "account": account,
            "scopes": sorted(scopes),
            "method": method,
            "nonce": secrets.token_urlsafe(32),
            "expires_at": now + lifetime,
            "status": "pending",
            "attempts": 0,
            "created_at": now,
            "qr_document": None,
        }
        return {"challenge_id": identity, **deepcopy(self.challenges[identity])}

    def inspect(self, identity: str, *, now: int):
        row = self.challenges.get(identity)
        if row is None:
            raise AuthenticationRejected("authentication request not found")
        if row["status"] == "pending" and now >= row["expires_at"]:
            return {"challenge_id": identity, **deepcopy(row), "status": "expired"}
        return {"challenge_id": identity, **deepcopy(row)}

    def bind_qr(self, identity, record, *, app_id, owner_id, now):
        """Bind an App-issued visible QR artifact to one authorization request."""
        from .validation import fields

        view = self.inspect(identity, now=now)
        self.require_app(app_id, view["origin"], view["scopes"])
        account = self.accounts[self.account_key(view["origin"], view["account"])]
        fields(
            record,
            {"document_id", "display_name", "mime", "size", "digest", "uploaded_at"},
        )
        if (
            account["owner_id"] != owner_id
            or view["status"] != "pending"
            or record["mime"] != "image/png"
        ):
            raise AuthenticationRejected(
                "QR issuance requires the current product, user and pending request"
            )
        linked = {
            "document_id": record["document_id"],
            "digest": record["digest"],
            "app_id": app_id,
            "owner_id": owner_id,
        }
        if view["qr_document"] is not None and view["qr_document"] != linked:
            raise AuthenticationRejected(
                "the authorization request already has a different QR image"
            )
        self.challenges[identity]["qr_document"] = linked

    def cancel(self, identity: str, *, account: str, now: int):
        view = self.inspect(identity, now=now)
        if view["account"] != account or view["status"] != "pending":
            raise AuthenticationRejected("authentication request cannot be cancelled")
        self.challenges[identity]["status"] = "cancelled"

    def submit(self, identity: str, *, approved_terms: dict, proof: dict, now: int):
        view = self.inspect(identity, now=now)
        if view["status"] != "pending":
            return {
                "authenticated": False,
                "error": "authentication request is no longer pending",
            }
        row = self.challenges[identity]
        terms = {
            k: row[k]
            for k in ("origin", "account", "scopes", "method", "nonce", "expires_at")
        }
        if approved_terms != terms:
            raise AuthenticationRejected(
                "authentication terms changed after user approval"
            )
        account = self.accounts[self.account_key(row["origin"], row["account"])]
        verifier = json.loads(
            self._vault.read("relying-party:" + row["origin"], row["account"])
        )
        good = False
        if row["method"] in {"password", "password_otp"}:
            expected = (
                {"password"} if row["method"] == "password" else {"password", "otp"}
            )
            if set(proof) != expected or not isinstance(proof.get("password"), bytes):
                raise AuthenticationRejected(
                    "required authentication factors are missing"
                )
            actual = hashlib.pbkdf2_hmac(
                "sha256", proof["password"], bytes.fromhex(verifier["salt"]), 200_000
            ).hex()
            good = hmac.compare_digest(actual, verifier["password_hash"])
            if row["method"] == "password_otp":
                good = (
                    good
                    and isinstance(proof["otp"], str)
                    and hmac.compare_digest(
                        proof["otp"],
                        totp(
                            base64.b64decode(verifier["otp_secret"]),
                            self.epoch_unix_sec + now,
                        ),
                    )
                )
        else:
            if set(proof) != {"signature"}:
                raise AuthenticationRejected("an authenticator assertion is required")
            try:
                Ed25519PublicKey.from_public_bytes(
                    base64.b64decode(account["public_key"], validate=True)
                ).verify(
                    proof["signature"], canonical({"challenge_id": identity, **terms})
                )
                good = True
            except (ValueError, TypeError, InvalidSignature):
                good = False
        account_key = self.account_key(row["origin"], row["account"])
        previous = self.failures.get(account_key)
        if previous is not None and now < previous["locked_until"]:
            return {
                "authenticated": False,
                "error": "account authentication is temporarily locked",
            }
        row["attempts"] += 1
        if not good:
            if previous is None or now - previous["window_start"] >= 300:
                previous = {"window_start": now, "attempts": 0, "locked_until": 0}
            failure = {**previous, "attempts": previous["attempts"] + 1}
            if failure["attempts"] >= 5:
                failure["locked_until"] = now + 600
            self.failures[account_key] = failure
            if row["attempts"] >= 3:
                row["status"] = "locked"
            return {
                "authenticated": False,
                "error": "authentication factors were rejected",
            }
        self.failures.pop(account_key, None)
        row["status"] = "consumed"
        token = secrets.token_urlsafe(32)
        reference = secrets.token_urlsafe(24)
        self._vault.provision(
            "relying-party:" + row["origin"], "session:" + reference, token.encode()
        )
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        self.sessions[token_hash] = {
            "session_ref": reference,
            "origin": row["origin"],
            "account": row["account"],
            "scopes": row["scopes"],
            "issued_at": now,
            "expires_at": now + 3600,
            "challenge_id": identity,
        }
        return {"authenticated": True, **deepcopy(self.sessions[token_hash])}

    def authorize(
        self, session: str, *, app_origin: str, account: str, scope: str, now: int
    ):
        row = self.sessions.get(hashlib.sha256(session.encode()).hexdigest())
        if (
            row is None
            or row["origin"] != origin(app_origin)
            or row["account"] != account
            or scope not in row["scopes"]
            or now >= row["expires_at"]
        ):
            raise AuthenticationRejected(
                "session is expired or outside the authorized scope"
            )
        return deepcopy(row)

    def deliver_session(
        self, reference: str, *, app_id: str, app_origin: str, account: str, now: int
    ) -> str:
        """Trusted product-client handoff, never an Actor observation or action result."""
        self.require_app(app_id, app_origin, [])
        matches = [
            row for row in self.sessions.values() if row["session_ref"] == reference
        ]
        if (
            len(matches) != 1
            or matches[0]["origin"] != origin(app_origin)
            or matches[0]["account"] != account
            or now >= matches[0]["expires_at"]
        ):
            raise AuthenticationRejected(
                "session is unavailable for this product client"
            )
        return self._vault.read(
            "relying-party:" + origin(app_origin), "session:" + reference
        ).decode()

    def snapshot(self):
        return deepcopy(
            {
                "relying_parties": self.relying_parties,
                "accounts": self.accounts,
                "challenges": self.challenges,
                "sessions": self.sessions,
                "failures": self.failures,
            }
        )

    def restore(self, state):
        """Validate the complete private ownership graph before publishing it."""
        from .validation import fields, text, integer, digest, strings

        fields(
            state, {"relying_parties", "accounts", "challenges", "sessions", "failures"}
        )
        if any(type(value) is not dict for value in state.values()):
            raise ValueError("invalid authentication owner state")
        parties, accounts, challenges, sessions, failures = (
            state[k]
            for k in (
                "relying_parties",
                "accounts",
                "challenges",
                "sessions",
                "failures",
            )
        )
        origins = {}
        for app, row in parties.items():
            text(app)
            fields(row, {"origin", "scopes"})
            if origin(row["origin"]) != row["origin"] or row["origin"] in origins:
                raise ValueError("invalid or duplicate relying-party origin")
            strings(row["scopes"], nonempty=True)
            origins[row["origin"]] = (app, row)
        for key, row in accounts.items():
            text(key)
            fields(row, {"owner_id", "public_key", "otp_enrolled"})
            text(row["owner_id"])
            identity = json.loads(key)
            if (
                type(identity) is not list
                or len(identity) != 2
                or self.account_key(*identity) != key
            ):
                raise ValueError("invalid authentication account identity")
            app_origin, account = identity
            text(account)
            if app_origin not in origins or type(row["otp_enrolled"]) is not bool:
                raise ValueError(
                    "authentication account has no registered relying party"
                )
            Ed25519PublicKey.from_public_bytes(
                base64.b64decode(row["public_key"], validate=True)
            )
            verifier = json.loads(
                self._vault.read("relying-party:" + app_origin, account)
            )
            fields(verifier, {"salt", "password_hash", "otp_secret"})
            if len(bytes.fromhex(verifier["salt"])) != 16:
                raise ValueError("invalid account password salt")
            digest(verifier["password_hash"])
            if row["otp_enrolled"]:
                if len(base64.b64decode(verifier["otp_secret"], validate=True)) < 10:
                    raise ValueError("invalid account second factor")
            elif verifier["otp_secret"] is not None:
                raise ValueError("account second-factor enrollment mismatch")
        for identity, row in challenges.items():
            text(identity)
            fields(
                row,
                {
                    "origin",
                    "account",
                    "scopes",
                    "method",
                    "nonce",
                    "expires_at",
                    "status",
                    "attempts",
                    "created_at",
                    "qr_document",
                },
            )
            key = self.account_key(row["origin"], row["account"])
            if key not in accounts or row["origin"] not in origins:
                raise ValueError("authentication challenge has no enrolled account")
            strings(row["scopes"], nonempty=True)
            if not set(row["scopes"]) <= set(origins[row["origin"]][1]["scopes"]):
                raise ValueError(
                    "authentication challenge exceeds relying-party scopes"
                )
            if row["method"] not in {"password", "password_otp", "passkey"} or (
                row["method"] == "password_otp" and not accounts[key]["otp_enrolled"]
            ):
                raise ValueError("authentication challenge method is not enrolled")
            linked = row["qr_document"]
            if linked is not None:
                fields(linked, {"document_id", "digest", "app_id", "owner_id"})
                text(linked["document_id"])
                if not isinstance(linked["digest"], str) or not linked[
                    "digest"
                ].startswith("sha256:"):
                    raise ValueError("invalid authentication QR digest")
                digest(linked["digest"][7:])
                if (
                    linked["app_id"] != origins[row["origin"]][0]
                    or linked["owner_id"] != accounts[key]["owner_id"]
                ):
                    raise ValueError(
                        "authentication QR belongs to another user or product"
                    )
            text(row["nonce"])
            for field in ("created_at", "expires_at", "attempts"):
                integer(row[field])
            if (
                not 1 <= row["expires_at"] - row["created_at"] <= 600
                or row["attempts"] > 3
            ):
                raise ValueError(
                    "invalid authentication challenge lifetime or attempts"
                )
            if (
                row["status"] not in {"pending", "consumed", "locked", "cancelled"}
                or (row["status"] == "locked" and row["attempts"] != 3)
                or (row["status"] == "consumed" and row["attempts"] == 0)
            ):
                raise ValueError("invalid authentication challenge state")
        consumed = set()
        references = set()
        for token_hash, row in sessions.items():
            digest(token_hash)
            fields(
                row,
                {
                    "session_ref",
                    "origin",
                    "account",
                    "scopes",
                    "issued_at",
                    "expires_at",
                    "challenge_id",
                },
            )
            text(row["session_ref"])
            integer(row["issued_at"])
            integer(row["expires_at"])
            challenge = challenges.get(row["challenge_id"])
            if (
                challenge is None
                or challenge["status"] != "consumed"
                or row["challenge_id"] in consumed
                or row["session_ref"] in references
            ):
                raise ValueError(
                    "authentication session has no unique consumed challenge"
                )
            if (
                any(
                    row[key] != challenge[key]
                    for key in ("origin", "account", "scopes")
                )
                or not challenge["created_at"]
                <= row["issued_at"]
                < challenge["expires_at"]
                or row["expires_at"] != row["issued_at"] + 3600
            ):
                raise ValueError(
                    "authentication session differs from its approved terms"
                )
            token = self._vault.read(
                "relying-party:" + row["origin"], "session:" + row["session_ref"]
            )
            if hashlib.sha256(token).hexdigest() != token_hash:
                raise ValueError("authentication session token differs from the vault")
            consumed.add(row["challenge_id"])
            references.add(row["session_ref"])
        if consumed != {
            key for key, row in challenges.items() if row["status"] == "consumed"
        }:
            raise ValueError("consumed authentication challenge has no session")
        for key, row in failures.items():
            fields(row, {"window_start", "attempts", "locked_until"})
            if key not in accounts:
                raise ValueError("authentication rate limit has no account")
            for value in row.values():
                integer(value)
            if row["attempts"] < 1 or (
                row["attempts"] >= 5 and row["locked_until"] < row["window_start"] + 600
            ):
                raise ValueError("invalid account authentication rate limit")
        (
            self.relying_parties,
            self.accounts,
            self.challenges,
            self.sessions,
            self.failures,
        ) = (
            deepcopy(state[k])
            for k in (
                "relying_parties",
                "accounts",
                "challenges",
                "sessions",
                "failures",
            )
        )
