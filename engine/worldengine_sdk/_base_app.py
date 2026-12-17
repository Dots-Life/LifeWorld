"""Base contract for an engine-owned application package.

An app owns its product-specific records and client read model while shared
cross-domain authority remains in kernel systems. Reads project those states
into user-facing results; writes publish domain events or schedule async work.
The browser never receives implementation objects, arbitrary method access,
hidden fields, or simulator controls.

The Python decorator marks runtime operation implementations only. The current
App Package Product Contract is the sole agent-visible operation/schema registry.
"""

from __future__ import annotations

import json
import re
from abc import ABC
from copy import deepcopy
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

_SENSITIVE_KEY_EXACT = frozenset({
    "password", "passwd", "passcode", "passphrase", "pwd",
    "secret", "token", "otp", "pin",
    "cvv", "cvc", "csc", "cvn", "security_code", "card_code",
    "card_number", "card_num", "cardnumber", "pan", "credit_card", "debit_card",
    "card_expiry", "expiry", "expiration", "exp_date", "exp_month", "exp_year",
    "expiry_month", "expiry_year", "expiration_month", "expiration_year",
    "ssn", "social_security", "tax_id",
    "verification_code", "confirmation_code", "auth_code", "reset_code",
    "recovery_code", "mfa_code", "totp",
    "api_key", "private_key", "access_token", "refresh_token", "credential",
    "credentials",
})
_SENSITIVE_KEY_TOKENS = frozenset({
    "password", "passwd", "passcode", "passphrase", "pwd",
    "secret", "cvv", "cvc", "csc", "otp", "ssn", "pin",
    "token", "credential", "credentials", "pan",
})
_SENSITIVE_ACTION_TOKENS = frozenset({
    "auth", "login", "signin", "sign_in", "register", "signup", "sign_up",
    "password", "passwd", "verify", "confirm", "otp", "mfa", "totp",
    "payment", "pay", "card", "checkout", "billing", "wallet",
})
_KEY_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _is_sensitive_action(action: str) -> bool:
    tokens = {t for t in _KEY_SPLIT_RE.split(action.lower()) if t}
    return bool(tokens & _SENSITIVE_ACTION_TOKENS)


def _is_sensitive_key(key: str, *, sensitive_action: bool) -> bool:
    norm = key.strip().lower()
    if not norm:
        return False
    compact = norm.replace("-", "_").replace(" ", "_")
    if compact in _SENSITIVE_KEY_EXACT:
        return True
    tokens = [t for t in _KEY_SPLIT_RE.split(norm) if t]
    token_set = set(tokens)
    if token_set & _SENSITIVE_KEY_TOKENS:
        return True
    if "card" in token_set and bool(token_set & {"number", "num", "no", "expiry", "exp", "expiration", "code"}):
        return True
    if "expiry" in token_set or "expiration" in token_set:
        return True
    if sensitive_action and compact in {"code", "verification", "card", "number"}:
        return True
    return False


def _sanitize_draft_value(value: Any, *, sensitive_action: bool) -> tuple[Any, bool]:
    """Recursively remove sensitive credential/payment fields from draft payloads."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        stripped = False
        for k, v in value.items():
            if isinstance(k, str) and _is_sensitive_key(k, sensitive_action=sensitive_action):
                stripped = True
                continue
            sub_val, sub_stripped = _sanitize_draft_value(v, sensitive_action=sensitive_action)
            if sub_stripped:
                stripped = True
            cleaned[k] = sub_val
        return cleaned, stripped
    if isinstance(value, list):
        out_list = []
        stripped = False
        for item in value:
            sub_val, sub_stripped = _sanitize_draft_value(item, sensitive_action=sensitive_action)
            if sub_stripped:
                stripped = True
            out_list.append(sub_val)
        return out_list, stripped
    return deepcopy(value), False


def _has_substantive_fields(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_substantive_fields(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_substantive_fields(v) for v in value)
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True

if TYPE_CHECKING:
    WorldContext = Any


def tool(description: str = "", visual: bool = False):
    """Mark an app method as an internal business command.

    Args:
        description: Product-facing description of what the command does.
        visual: If True, this tool can also return a rendered visual payload
            when the environment channel mode is "dual".
    """

    def deco(fn: Callable) -> Callable:
        fn._is_tool = True  # type: ignore[attr-defined]
        fn._tool_description = description  # type: ignore[attr-defined]
        fn._tool_visual = visual  # type: ignore[attr-defined]
        return fn

    return deco


class BaseApp(ABC):
    name: str = "base"  # fictional brand name, e.g. "旅途星球"
    app_id: str = "base"  # stable slug, e.g. "travel"
    description: str = ""
    STATE_SCHEMA_ID = "lifeworld.app-state"
    PUBLIC_PROJECTION_OWNERS: ClassVar[dict[str, str | tuple[str, str]]] = {}

    def __init__(self, ctx: "WorldContext"):
        self.ctx = ctx
        self.current_user: str | None = None
        self._client_state: dict[str, list[dict[str, Any]]] = {
            "recent_activity": [],
            "drafts": [],
            "favorites": [],
            "recent_searches": [],
        }
        self._receipts: dict[str, dict[str, Any]] = {}

    def set_user(self, user_id: str) -> None:
        """Set the acting user (the persona the agent is assisting)."""
        self.current_user = user_id

    def _actor_bucket_key(self) -> str:
        return self.current_user or ""

    def _trim_actor_list(self, bucket: str, actor: str, limit: int) -> None:
        items = self._client_state.setdefault(bucket, [])
        actor_indices = [
            idx
            for idx, entry in enumerate(items)
            if isinstance(entry, dict) and entry.get("_actor_id", "") == actor
        ]
        overflow = len(actor_indices) - limit
        if overflow > 0:
            drop = set(actor_indices[:overflow])
            self._client_state[bucket] = [
                entry for idx, entry in enumerate(items) if idx not in drop
            ]

    @property
    def client_state(self) -> dict[str, list[dict[str, Any]]]:
        actor = self._actor_bucket_key()
        projected: dict[str, list[dict[str, Any]]] = {}
        for bucket in ("recent_activity", "drafts", "favorites", "recent_searches"):
            entries = self._client_state.get(bucket, [])
            visible: list[dict[str, Any]] = []
            for entry in entries:
                if isinstance(entry, dict) and "_actor_id" in entry:
                    if entry["_actor_id"] != actor:
                        continue
                    item = deepcopy(entry)
                    item.pop("_actor_id", None)
                    visible.append(item)
                elif bucket == "favorites" or not actor:
                    visible.append(deepcopy(entry))
            projected[bucket] = visible
        return projected

    def record_activity(self, action: str, *, ok: bool, source: str) -> None:
        actor = self._actor_bucket_key()
        self._client_state.setdefault("recent_activity", []).append(
            {
                "action": action,
                "ok": ok,
                "source": source,
                "at": self.ctx.clock.iso(),
                "_actor_id": actor,
            }
        )
        self._trim_actor_list("recent_activity", actor, 40)

    def record_search(self, action: str, query: dict[str, Any]) -> None:
        actor = self._actor_bucket_key()
        self._client_state.setdefault("recent_searches", []).append(
            {
                "action": action,
                "query": deepcopy(query),
                "at": self.ctx.clock.iso(),
                "_actor_id": actor,
            }
        )
        self._trim_actor_list("recent_searches", actor, 20)

    def save_draft(self, action: str, payload: dict[str, Any]) -> None:
        sensitive_action = _is_sensitive_action(action)
        cleaned, stripped = _sanitize_draft_value(payload, sensitive_action=sensitive_action)
        if stripped and (sensitive_action or not _has_substantive_fields(cleaned)):
            return
        actor = self._actor_bucket_key()
        self._client_state.setdefault("drafts", []).append(
            {
                "action": action,
                "payload": cleaned,
                "at": self.ctx.clock.iso(),
                "_actor_id": actor,
            }
        )
        self._trim_actor_list("drafts", actor, 20)

    def remember_receipt(self, request_id: str, receipt: dict[str, Any]) -> None:
        self._receipts[request_id] = deepcopy(receipt)
        while len(self._receipts) > 100:
            self._receipts.pop(next(iter(self._receipts)))

    def get_receipt(self, request_id: str) -> dict[str, Any] | None:
        receipt = self._receipts.get(request_id)
        return deepcopy(receipt) if receipt is not None else None

    def refresh_state(self) -> None:
        """Project resolved kernel work into this app's local read model."""

    def _snapshot_runtime(self) -> dict[str, Any]:
        """Serialize app-owned state through the protected lifecycle namespace.

        Public products may legitimately offer operations named ``snapshot``
        or ``restore``. Hosts and isolated workers never use those names for
        lifecycle dispatch.
        """
        owned: dict[str, Any] = {}
        for name, value in vars(self).items():
            if name in {"ctx", "current_user", "_client_state", "_receipts"}:
                continue
            try:
                json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                continue
            owned[name] = deepcopy(value)
        return {
            "schema_id": self.STATE_SCHEMA_ID,
            "current_user": self.current_user,
            "owned": owned,
            "client_state": deepcopy(self._client_state),
            "receipts": deepcopy(self._receipts),
        }

    def _restore_runtime(self, state: dict[str, Any]) -> None:
        """Restore current runtime state, independently of product operations."""
        migrated = BaseApp._validate_runtime_state(self, dict(state))
        self.current_user = migrated.get("current_user", self.current_user)
        for name, value in migrated.get("owned", {}).items():
            if name not in {"ctx", "current_user"}:
                setattr(self, name, deepcopy(value))
        self._client_state.update(deepcopy(migrated.get("client_state", {})))
        self._receipts = deepcopy(migrated.get("receipts", {}))

    def _validate_runtime_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Validate an App snapshot against the exact current release contract."""
        if state.get("schema_id") != self.STATE_SCHEMA_ID:
            raise ValueError(f"{self.app_id} snapshot has unsupported schema")
        if not isinstance(state.get("owned"), dict):
            raise ValueError(f"{self.app_id} snapshot owned state must be an object")
        if not isinstance(state.get("client_state"), dict):
            raise ValueError(f"{self.app_id} snapshot client_state must be an object")
        if not isinstance(state.get("receipts"), dict):
            raise ValueError(f"{self.app_id} snapshot receipts must be an object")
        return state

    def public_view(self) -> dict[str, Any]:
        """Return the exact, explicitly owned Product Contract projection.

        Each trusted App must name the attribute/property or no-argument read
        helper that owns every public collection. A two-item source tuple also
        names the required field in a helper result. Reflection by collection
        name and missing-value defaults are intentionally unsupported: a stale
        Product Contract must fail closed instead of rendering an empty page.
        """
        package = getattr(self, "_package_manifest", None)
        if package is None:
            raise RuntimeError(f"App Package was not injected for {self.app_id!r}")
        declared = tuple(package.interaction.public_collections)
        owners = type(self).PUBLIC_PROJECTION_OWNERS
        if set(owners) != set(declared) or len(owners) != len(declared):
            raise RuntimeError(
                f"{self.app_id} public projection ownership mismatch: "
                f"missing={sorted(set(declared) - set(owners))} "
                f"unknown={sorted(set(owners) - set(declared))}"
            )
        result: dict[str, Any] = {}
        operation_kinds = {
            operation.name: operation.interaction_kind
            for operation in package.interaction.operations
        }
        source_cache: dict[str, Any] = {}
        for collection in declared:
            if collection.startswith("_"):
                raise RuntimeError(
                    f"{self.app_id} public collection cannot be private: {collection!r}"
                )
            source = owners[collection]
            if isinstance(source, str):
                owner_name, result_field = source, ""
            elif (
                isinstance(source, tuple)
                and len(source) == 2
                and all(isinstance(item, str) and item for item in source)
            ):
                owner_name, result_field = source
            else:
                raise RuntimeError(
                    f"{self.app_id} public collection has an invalid owner: "
                    f"{collection!r}"
                )
            if owner_name not in source_cache:
                try:
                    owner = getattr(self, owner_name)
                except AttributeError as exc:
                    raise RuntimeError(
                        f"{self.app_id} public collection owner is absent: "
                        f"{collection!r} -> {owner_name!r}"
                    ) from exc
                if callable(owner):
                    if operation_kinds.get(owner_name, "query") != "query":
                        raise RuntimeError(
                            f"{self.app_id} public collection owner cannot be a "
                            f"command: {owner_name!r}"
                        )
                    owner = owner()
                source_cache[owner_name] = owner
            value = source_cache[owner_name]
            if result_field:
                if not isinstance(value, dict) or result_field not in value:
                    raise RuntimeError(
                        f"{self.app_id} public collection owner omitted required "
                        f"field: {collection!r} -> {owner_name!r}.{result_field}"
                    )
                value = value[result_field]
            if not isinstance(value, (dict, list, tuple)):
                raise RuntimeError(
                    f"{self.app_id} public collection owner returned no projection: "
                    f"{collection!r}"
                )
            result[collection] = deepcopy(value)
        return result

    # ---- tool discovery / MCP schema ----

    def list_tools(self) -> list[dict[str, Any]]:
        """Project the installed Product Contract; Python reflection is not a contract."""
        package = getattr(self, "_package_manifest", None)
        if package is None:
            raise RuntimeError(f"App Package was not injected for {self.app_id!r}")
        schemas = []
        for operation in package.interaction.operations:
            method = getattr(self, operation.name, None)
            if not callable(method):
                raise RuntimeError(
                    f"{self.app_id}.{operation.name} has no runtime implementation"
                )
            schemas.append(
                {
                    "name": f"{self.app_id}.{operation.name}",
                    "description": str(operation.ui["result"].get("title", "")),
                    "input_schema": deepcopy(operation.input_schema),
                }
            )
        return schemas

    # ---- convenience ----

    def _kernel(self):
        """Return the compiler-injected, capability-scoped World Kernel port."""
        port = getattr(self.ctx, "kernel_port", None)
        if port is None:
            raise RuntimeError(f"KernelPort was not injected for {self.app_id!r}")
        return port

    def _sec_of(self, when: str, default_hour: int = 9) -> int | None:
        """Parse an agent-supplied date/time into an absolute world second.

        Tools take real dates ("2026-09-15", "2026-09-15T09:30") rather than
        raw world seconds: the agent should be booking a Tuesday morning, not
        second 1,234,567. A bare date means ``default_hour`` that day.

        Returns None if the string is not a date, so the caller can hand the
        agent a usable error instead of a stack trace.
        """
        text = str(when or "").strip()
        try:
            moment = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is not None or moment.utcoffset() is not None:
            return None
        if moment.hour == 0 and moment.minute == 0 and len(text) == 10:
            moment = moment.replace(hour=default_hour)
        local_moment = moment.replace(tzinfo=self.ctx.clock.timezone)
        return self.ctx.clock.sec_of(local_moment)
