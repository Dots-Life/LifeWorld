from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from litellm.proxy._types import UserAPIKeyAuth

from lifeworld.model_service.dump import append_event, identity_for_token, state_root
from lifeworld.model_service.io import dump_writer
from lifeworld.model_service.capabilities import (
    declared_tool_surface,
    validate_request_capabilities,
)

INFERENCE_ROUTES = {
    "/v1/messages",
    "/v1/chat/completions",
    "/v1/responses",
    "/responses",
}


def _visible_name(alias: str) -> str | None:
    """The upstream name clients may use for ``alias`` (v3.6 F-3)."""
    from lifeworld.model_service.configuration import visible_model_name
    from lifeworld.model_service.registry import registered_models

    try:
        rows = registered_models(state_root())
    except (OSError, ValueError, KeyError):
        return None
    row = next((m for m in rows if m["model_name"] == alias), None)
    return visible_model_name(row) if row is not None else None


def _rebind_parsed_body(request: Request, body: dict) -> None:
    """Make every later body read (LiteLLM's and FastAPI's) see ``body``.

    LiteLLM reads the request body once and caches it on the ASGI scope
    (``parsed_body``); route handlers then use that cache. Starlette caches
    ``request.json()`` on ``_json``. Both must carry the alias so routing,
    accounting and evidence stay keyed by it.
    """
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict):
        scope["parsed_body"] = (tuple(body.keys()), body)
    request._json = body


async def _finish_terminal(identity, request_id, error, stage):
    """Own terminal publication through writer admission and repeated cancellation."""
    cancelled = isinstance(error, asyncio.CancelledError)
    status = 499 if cancelled else getattr(error, "status_code", 503)
    cancelled = cancelled or status == 499
    publication = asyncio.create_task(
        dump_writer.run(
            append_event,
            state_root(),
            identity,
            request_id,
            "cancelled" if cancelled else "failure",
            error={
                "type": "admission_cancelled"
                if cancelled
                else (
                    "unsupported_model_capability"
                    if stage == "capability_validation" and status == 400
                    else "admission_unavailable"
                ),
                "status_code": status,
                "stage": stage,
                "exception_type": type(error).__name__,
            },
            ordering_key=request_id,
        )
    )
    recancelled = False
    while not publication.done():
        try:
            await asyncio.shield(publication)
        except asyncio.CancelledError:
            recancelled = True
    publication.result()
    if recancelled:
        raise asyncio.CancelledError


async def authenticate(request: Request, api_key: str) -> UserAPIKeyAuth:
    if not isinstance(api_key, str) or not api_key:
        raise HTTPException(401, "model service identity is required")
    try:
        identity = await asyncio.to_thread(
            lambda: identity_for_token(state_root(), api_key.removeprefix("Bearer "))
        )
    except (FileNotFoundError, ValueError):
        raise HTTPException(401, "invalid model service identity") from None
    if request.url.path not in INFERENCE_ROUTES | {
        "/v1/messages/count_tokens",
        "/v1/models",
        "/models",
    }:
        raise HTTPException(
            403, "model identity cannot access administrative endpoints"
        )
    try:
        body = await request.json() if request.method == "POST" else {}
    except ValueError:
        raise HTTPException(400, "request body must be JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be an object")
    requested = body.get("model", identity["model"])
    if requested != identity["model"]:
        # v3.6 F-3: clients see the upstream name, never the platform alias.
        # Accept exactly the bound alias's visible name and route it as the
        # alias; any other model stays forbidden.
        if requested != _visible_name(identity["model"]):
            raise HTTPException(
                403, "model identity is restricted to its configured model"
            )
        body["model"] = identity["model"]
        _rebind_parsed_body(request, body)
    controller_call_id = request.headers.get("x-lifeworld-judge-call-id")
    if controller_call_id is not None:
        if identity["principal"] != "judge":
            raise HTTPException(403, "Judge call ownership requires a Judge identity")
        try:
            if str(UUID(controller_call_id)) != controller_call_id:
                raise ValueError("noncanonical call identity")
        except (ValueError, AttributeError):
            raise HTTPException(400, "invalid Judge call identity") from None
    request_id = str(uuid4())
    from .capacity import capacity_request

    capacity = capacity_request.get()
    if capacity is not None:
        capacity.update(
            stream=body.get("stream") is True,
            identity={**identity, "request_id": request_id},
        )
    if request.url.path in INFERENCE_ROUTES:
        published = False

        def publish_request():
            nonlocal published
            append_event(
                state_root(),
                identity,
                request_id,
                "request",
                route=request.url.path,
                raw=body,
                tool_surface=declared_tool_surface(body),
                **(
                    {"controller_call_id": controller_call_id}
                    if controller_call_id
                    else {}
                ),
            )
            published = True

        from .request_admission import admit_request

        stage = "request_publication"
        try:
            # DumpWriter drains admitted I/O before propagating cancellation.
            # The flag distinguishes that case from cancellation while still
            # waiting for a writer slot, when no request has been published.
            await dump_writer.run(publish_request, ordering_key=request_id)
            stage = "model_registration"
            from .hotload import ensure_model

            registry = await ensure_model(state_root(), identity["model"])
            if registry is not None:
                # Immutable per-request evidence travels with archived events;
                # the gateway's startup provenance is never rewritten.
                await dump_writer.run(
                    append_event,
                    state_root(),
                    identity,
                    request_id,
                    "model_registry",
                    registry=registry,
                    ordering_key=request_id,
                )
            stage = "capability_validation"
            validate_request_capabilities(body)
            stage = "admission"
            raw_body = await request.body() if request.method == "POST" else b""
            estimated_tokens = max(1, len(raw_body) // 4) if raw_body else 0
            await admit_request(
                {**identity, "request_id": request_id},
                request,
                estimated_tokens=estimated_tokens,
            )
            stage = "admission_publication"
            await dump_writer.run(
                append_event,
                state_root(),
                identity,
                request_id,
                "admitted",
                ordering_key=request_id,
            )
        except (Exception, asyncio.CancelledError) as error:
            if published:
                await _finish_terminal(identity, request_id, error, stage)
            if isinstance(error, OSError) and stage == "admission":
                raise HTTPException(
                    503, "model admission service is unavailable"
                ) from None
            raise
    else:
        # SDK discovery/token counting can precede the first inference call.
        # Load the bound alias without creating a fictitious model request.
        from .hotload import ensure_model

        await ensure_model(state_root(), identity["model"])
    return UserAPIKeyAuth(
        user_id=identity["trial"],
        key_alias=identity["principal"],
        models=[identity["model"]],
        metadata={"lifeworld_dump": {**identity, "request_id": request_id}}
        if request.url.path in INFERENCE_ROUTES
        else {},
    )
