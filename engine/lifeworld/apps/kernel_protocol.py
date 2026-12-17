"""Trusted execution and authorization for the public App value contracts."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from typing import Any
from lifeworld.core.identifiers import new_identifier
from worldengine_sdk.app_contracts import (  # noqa: F401
    APP_KERNEL_PROTOCOL_ID,
    AppKernelProtocolError,
    CapabilityDenied,
    AppUnavailable,
    KernelCapabilityGrant,
    AppPeerGrant,
    AppPermissionProfile,
    KernelQuery,
    KernelIntent,
    KernelIntentBatch,
    KernelResult,
    KernelBackend,
    AppRequest,
    AppResponse,
    AppPeerHandler,
    _json_object,
)


class AppRequestBroker:
    """Capability-checked, auditable broker for app-to-app delegation."""

    def __init__(self, max_depth: int = 8):
        self.max_depth = max_depth
        self._handlers: dict[str, AppPeerHandler] = {}
        self._idempotency: dict[tuple[str, str, str, str], AppResponse] = {}
        self.log: list[dict[str, Any]] = []

    def register(self, app_id: str, handler: AppPeerHandler) -> None:
        if not app_id:
            raise ValueError("app_id is required")
        if app_id in self._handlers:
            raise ValueError(f"app endpoint already registered: {app_id}")
        self._handlers[app_id] = handler

    def dispatch(
        self, request: AppRequest, permissions: AppPermissionProfile
    ) -> AppResponse:
        if request.protocol_id != APP_KERNEL_PROTOCOL_ID:
            raise CapabilityDenied("unsupported app request protocol")
        if request.source_app_id != permissions.app_id:
            raise CapabilityDenied("request source does not match permission profile")
        permissions.peer_grant_for(request.target_app_id, request.operation)
        if request.depth > self.max_depth:
            raise CapabilityDenied("maximum app delegation depth exceeded")
        handler = self._handlers.get(request.target_app_id)
        if handler is None:
            raise AppUnavailable(f"app is not installed: {request.target_app_id}")

        cache_key = None
        if request.idempotency_key:
            cache_key = (
                request.source_app_id,
                request.target_app_id,
                request.operation,
                request.idempotency_key,
            )
            cached = self._idempotency.get(cache_key)
            if cached is not None:
                response = replace(cached, request_id=request.request_id)
                self._record(request, response, cached=True)
                return response

        response = handler(request)
        if not isinstance(response, AppResponse):
            raise TypeError("app endpoint must return AppResponse")
        if response.request_id != request.request_id:
            raise ValueError("app response request_id mismatch")
        if response.target_app_id != request.target_app_id:
            raise ValueError("app response target mismatch")
        if cache_key is not None:
            self._idempotency[cache_key] = response
        self._record(request, response, cached=False)
        return response

    def _record(
        self, request: AppRequest, response: AppResponse, *, cached: bool
    ) -> None:
        self.log.append(
            {
                "request_id": request.request_id,
                "source_app_id": request.source_app_id,
                "target_app_id": request.target_app_id,
                "operation": request.operation,
                "causal_chain_id": request.causal_chain_id,
                "parent_request_id": request.parent_request_id,
                "depth": request.depth,
                "ok": response.ok,
                "error_code": response.error_code,
                "cached": cached,
            }
        )


class KernelPort:
    """The only kernel/app handle made available to pluggable app code."""

    def __init__(
        self,
        backend: KernelBackend,
        permissions: AppPermissionProfile,
        actor_id: str,
        broker: AppRequestBroker | None = None,
        binding: dict[str, Any] | None = None,
    ):
        if not actor_id:
            raise ValueError("actor_id is required")
        self.backend = backend
        self.permissions = permissions
        self.actor_id = actor_id
        self.broker = broker
        self.binding = _json_object(binding or {}, "app binding")

    def _effective_grant(self, grant: KernelCapabilityGrant) -> KernelCapabilityGrant:
        """Attach compiler scope and reject package-forged reserved constraints."""

        constraints = {
            key: deepcopy(value)
            for key, value in grant.constraints.items()
            if not str(key).startswith(("_tenant_", "_actor_"))
        }
        if not self.binding:
            return replace(grant, constraints=constraints)
        mode = str(self.binding.get("mode", "")).strip()
        if mode == "local_personal":
            return replace(grant, constraints=constraints)
        if self.binding.get("actor_delegation"):
            constraints["_actor_organization_ref"] = str(
                self.binding["actor_delegation"]
            )
        constraints["_tenant_mode"] = mode
        constraints["_tenant_operator_ref"] = str(
            self.binding.get("operator_ref", "")
        ).strip()
        constraints["_tenant_institution_refs"] = [
            str(item) for item in self.binding.get("institution_refs", ())
        ]
        constraints["_tenant_provider_scope"] = deepcopy(
            self.binding.get("provider_scope") or {}
        )
        return replace(grant, constraints=constraints)

    @property
    def app_id(self) -> str:
        return self.permissions.app_id

    def query(
        self,
        capability: str,
        payload: dict[str, Any],
        *,
        resource_ref: str = "",
        request_id: str = "",
    ) -> KernelResult:
        from ..authoring.access import select_grant

        grant = select_grant(
            self.permissions,
            capability,
            payload,
            resource_ref,
            resolve=getattr(self.backend, "resource_aliases", None),
        )
        grant = self._effective_grant(grant)
        request = KernelQuery(
            source_app_id=self.app_id,
            actor_id=self.actor_id,
            capability=capability,
            payload=payload,
            resource_ref=resource_ref,
            request_id=request_id or new_identifier(),
        )
        return self.backend.query(request, grant)

    def prepare(
        self,
        intents: Sequence[KernelIntent],
        *,
        idempotency_key: str = "",
        request_id: str = "",
    ) -> tuple[KernelIntentBatch, tuple[KernelCapabilityGrant, ...]]:
        values = tuple(intents)
        from ..authoring.access import select_grant

        grants = tuple(
            self._effective_grant(
                select_grant(
                    self.permissions,
                    intent.capability,
                    intent.payload,
                    intent.resource_ref,
                    resolve=getattr(self.backend, "resource_aliases", None),
                )
            )
            for intent in values
        )
        batch = KernelIntentBatch(
            source_app_id=self.app_id,
            actor_id=self.actor_id,
            intents=values,
            request_id=request_id or new_identifier(),
            idempotency_key=idempotency_key,
        )
        return batch, grants

    def submit(
        self,
        intents: Sequence[KernelIntent],
        *,
        idempotency_key: str = "",
        request_id: str = "",
    ) -> KernelResult:
        batch, grants = self.prepare(
            intents, idempotency_key=idempotency_key, request_id=request_id
        )
        if any(intent.instance_id for intent in batch.intents):
            raise CapabilityDenied("package intents require an authorized content host")
        return self.backend.apply(batch, grants)

    def admit(
        self,
        intents: Sequence[KernelIntent],
        *,
        idempotency_key: str = "",
        request_id: str = "",
    ) -> KernelResult:
        """One atomic admission; each authorized step sees the previous step.

        Only canonical intents participate. App-local mutations and external I/O
        are not transactional; persistent package records use the plugin SDK.
        """
        batch, grants = self.prepare(
            intents, idempotency_key=idempotency_key, request_id=request_id
        )
        if any(intent.instance_id for intent in batch.intents):
            raise CapabilityDenied("package intents require an authorized content host")
        from ..authoring.contracts import capability, validate_resource_scope

        for intent in batch.intents:
            contract = capability(intent.capability, kind="command")
            contract.validate_input(intent.payload)
            validate_resource_scope(
                contract,
                intent.payload,
                self.permissions,
                resolve=getattr(self.backend, "resource_aliases", None),
            )
        return self.backend.admit(batch, grants)

    def intent(
        self,
        capability: str,
        payload: dict[str, Any],
        *,
        resource_ref: str = "",
        idempotency_key: str = "",
        request_id: str = "",
    ) -> KernelResult:
        return self.submit(
            (KernelIntent(capability, payload, resource_ref),),
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def request_app(
        self,
        target_app_id: str,
        operation: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str = "",
        parent: AppRequest | None = None,
        request_id: str = "",
    ) -> AppResponse:
        if self.broker is None:
            raise AppUnavailable("no app request broker is configured")
        current_id = request_id or new_identifier()
        request = AppRequest(
            source_app_id=self.app_id,
            target_app_id=target_app_id,
            actor_id=self.actor_id,
            operation=operation,
            payload=payload,
            request_id=current_id,
            idempotency_key=idempotency_key,
            causal_chain_id=(parent.causal_chain_id if parent else current_id),
            parent_request_id=(parent.request_id if parent else ""),
            depth=(parent.depth + 1 if parent else 0),
        )
        return self.broker.dispatch(request, self.permissions)
