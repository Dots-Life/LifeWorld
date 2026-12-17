"""Capability-scoped boundary between pluggable apps and the World Kernel.

Consumer-facing app clients remain product-specific. This protocol only
standardizes how an app backend reads authoritative kernel projections, submits
mutating intents, or delegates work to another installed app. App code never
receives ``WorldContext`` through this interface.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Protocol
from ._identifiers import new_identifier


APP_KERNEL_PROTOCOL_ID = "lifeworld.app-kernel"


class AppKernelProtocolError(Exception):
    code = "app_kernel_protocol_id_error"


class CapabilityDenied(AppKernelProtocolError):
    code = "capability_denied"


class AppUnavailable(AppKernelProtocolError):
    code = "app_unavailable"


def _json_object(value: dict[str, Any], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be JSON-serializable") from exc
    return deepcopy(value)


def _matches(pattern: str, value: str) -> bool:
    return bool(pattern and value and fnmatchcase(value, pattern))


@dataclass(frozen=True)
class KernelCapabilityGrant:
    """One effective permission granted to an app instance.

    ``capability`` and ``resources`` accept shell-style wildcards. Constraints
    are opaque to the protocol and are passed to the authoritative kernel
    backend for domain-specific enforcement, such as payment limits.
    """

    capability: str
    resources: tuple[str, ...] = ("*",)
    constraints: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.capability:
            raise ValueError("capability is required")
        if not self.resources:
            raise ValueError("at least one resource scope is required")
        object.__setattr__(
            self, "constraints", _json_object(self.constraints, "constraints")
        )

    def allows(self, capability: str, resource_ref: str = "") -> bool:
        if not _matches(self.capability, capability):
            return False
        if self.resources == ("*",):
            return True
        if not resource_ref:
            return False
        return any(_matches(pattern, resource_ref) for pattern in self.resources)


@dataclass(frozen=True)
class AppPeerGrant:
    """Operations one app may request from another installed app."""

    target_app_id: str
    operations: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.target_app_id or not self.operations:
            raise ValueError("peer target and operations are required")

    def allows(self, target_app_id: str, operation: str) -> bool:
        return self.target_app_id == target_app_id and any(
            _matches(pattern, operation) for pattern in self.operations
        )


@dataclass(frozen=True)
class AppPermissionProfile:
    """Resolved grants for one concrete app installation.

    Package manifests request capabilities; the Task Package grants a subset.
    The compiler persists the resulting profile in the task lockfile.
    """

    app_id: str
    kernel: tuple[KernelCapabilityGrant, ...] = ()
    peers: tuple[AppPeerGrant, ...] = ()

    def __post_init__(self) -> None:
        if not self.app_id:
            raise ValueError("app_id is required")
        object.__setattr__(self, "kernel", tuple(self.kernel))
        object.__setattr__(self, "peers", tuple(self.peers))

    def kernel_grant_for(
        self, capability: str, resource_ref: str = ""
    ) -> KernelCapabilityGrant:
        for grant in self.kernel:
            if grant.allows(capability, resource_ref):
                return grant
        raise CapabilityDenied(
            f"app {self.app_id!r} is not allowed to use kernel capability "
            f"{capability!r} on {resource_ref or '<unspecified>'!r}"
        )

    def has_kernel_capability(self, capability: str) -> bool:
        return any(_matches(grant.capability, capability) for grant in self.kernel)

    def peer_grant_for(self, target_app_id: str, operation: str) -> AppPeerGrant:
        for grant in self.peers:
            if grant.allows(target_app_id, operation):
                return grant
        raise CapabilityDenied(
            f"app {self.app_id!r} is not allowed to request "
            f"{target_app_id!r}.{operation}"
        )


@dataclass(frozen=True)
class KernelQuery:
    source_app_id: str
    actor_id: str
    capability: str
    payload: dict[str, Any]
    resource_ref: str = ""
    request_id: str = field(default_factory=lambda: new_identifier())
    protocol_id: str = APP_KERNEL_PROTOCOL_ID

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", _json_object(self.payload, "payload"))


@dataclass(frozen=True)
class KernelIntent:
    capability: str
    payload: dict[str, Any]
    resource_ref: str = ""
    intent_id: str = field(default_factory=lambda: new_identifier())
    instance_id: str = ""

    def __post_init__(self) -> None:
        if (
            type(self.instance_id) is not str
            or self.instance_id != self.instance_id.strip()
        ):
            raise ValueError("intent instance_id must be an exact string")
        if not self.capability:
            raise ValueError("intent capability is required")
        object.__setattr__(self, "payload", _json_object(self.payload, "payload"))


@dataclass(frozen=True)
class KernelIntentBatch:
    source_app_id: str
    actor_id: str
    intents: tuple[KernelIntent, ...]
    request_id: str = field(default_factory=lambda: new_identifier())
    idempotency_key: str = ""
    protocol_id: str = APP_KERNEL_PROTOCOL_ID

    def __post_init__(self) -> None:
        object.__setattr__(self, "intents", tuple(self.intents))
        if not self.intents:
            raise ValueError("an intent batch cannot be empty")


@dataclass(frozen=True)
class KernelResult:
    ok: bool
    result: dict[str, Any]
    request_id: str
    error_code: str = ""
    changed_refs: tuple[str, ...] = ()
    kernel_revision: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "result", _json_object(self.result, "result"))
        object.__setattr__(self, "changed_refs", tuple(self.changed_refs))

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class KernelBackend(Protocol):
    """Authoritative implementation owned by the World Kernel."""

    def query(
        self, request: KernelQuery, grant: KernelCapabilityGrant
    ) -> KernelResult: ...

    def apply(
        self,
        request: KernelIntentBatch,
        grants: tuple[KernelCapabilityGrant, ...],
    ) -> KernelResult: ...

    def admit(
        self,
        request: KernelIntentBatch,
        grants: tuple[KernelCapabilityGrant, ...],
    ) -> KernelResult: ...


@dataclass(frozen=True)
class AppRequest:
    source_app_id: str
    target_app_id: str
    actor_id: str
    operation: str
    payload: dict[str, Any]
    request_id: str = field(default_factory=lambda: new_identifier())
    idempotency_key: str = ""
    causal_chain_id: str = ""
    parent_request_id: str = ""
    depth: int = 0
    protocol_id: str = APP_KERNEL_PROTOCOL_ID

    def __post_init__(self) -> None:
        if not self.source_app_id or not self.target_app_id or not self.operation:
            raise ValueError("source, target, and operation are required")
        if self.depth < 0:
            raise ValueError("request depth cannot be negative")
        object.__setattr__(self, "payload", _json_object(self.payload, "payload"))
        if not self.causal_chain_id:
            object.__setattr__(self, "causal_chain_id", self.request_id)


@dataclass(frozen=True)
class AppResponse:
    request_id: str
    target_app_id: str
    ok: bool
    result: dict[str, Any]
    error_code: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "result", _json_object(self.result, "result"))


AppPeerHandler = Callable[[AppRequest], AppResponse]
