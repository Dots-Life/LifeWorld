from __future__ import annotations

import asyncio

import anyio
import base64
from copy import deepcopy
import json
import re
from uuid import uuid4

from fastapi import HTTPException
from litellm import model_cost
from litellm.constants import LITELLM_LOGGING_NO_UPSTREAM_LLM_CALL
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.litellm_logging import StandardLoggingPayloadSetup

from lifeworld.model_service.configuration import request_byte_limits
from lifeworld.model_service.dump import append_event, normalized_usage, state_root
from lifeworld.model_service.io import dump_writer
from litellm.responses.litellm_completion_transformation.namespace_tools import (
    ModelOutputToolError,
)
from lifeworld.model_service.stream_protocol import StreamEvents


STREAM_CLEANUP_TIMEOUT_SEC = 30
_detached_stream_cleanups = set()


def _retain_stream_cleanup(task):
    # An admitted durable write remains owned if its storage thread ignores
    # cancellation. It may finish later, but cannot hold the HTTP owner forever.
    _detached_stream_cleanups.add(task)

    def finished(value):
        _detached_stream_cleanups.discard(value)
        if not value.cancelled():
            value.exception()

    task.add_done_callback(finished)


def _request_limits() -> dict[str, int]:
    from .registry import registered_models

    return request_byte_limits(registered_models(state_root()))


def _stop_sequences() -> dict[str, list[str]]:
    from .configuration import provider_stop_sequences
    from .registry import registered_models

    try:
        root = state_root()
    except KeyError:  # no model-service state (isolated preflight, unit hooks)
        return {}
    return provider_stop_sequences(registered_models(root))


def apply_provider_stop(data, stops) -> list[str] | None:
    """Merge declared provider end tokens into ``stop`` (v3.6 I-3).

    Client stops are kept; declared tokens are appended once. OpenAI-style
    upstreams accept at most 4 stop strings, so client entries win if the
    union would exceed that. Returns the tokens added, if any.
    """
    if not stops or not isinstance(data, dict):
        return None
    current = data.get("stop")
    client = [current] if isinstance(current, str) else list(current or [])
    merged = list(dict.fromkeys(client + [s for s in stops if s not in client]))[:4]
    added = [s for s in merged if s not in client]
    if not added:
        return None
    data["stop"] = merged
    return added


class ProviderBodies:
    """Provider request-body sizes of recent attempts, by LiteLLM call id.

    Compact JSON is the smallest body any provider adapter can send, so a size
    above a declared limit proves the upstream request exceeded it.
    """

    def __init__(self):
        # Entries belong to in-flight calls and are released by their terminal
        # hooks. A concurrent call must never evict another call's evidence.
        self._sizes: dict[str, int] = {}

    def record_size(self, call_id, size):
        if call_id is not None:
            self._sizes[call_id] = size

    def pop(self, call_id) -> int | None:
        return self._sizes.pop(call_id, None)


provider_bodies = ProviderBodies()


def _plain(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


def _metadata(kwargs):
    # Messages/Responses keep proxy auth in litellm_metadata while their native
    # metadata field belongs to the caller. Use the same merge as standard logs.
    return StandardLoggingPayloadSetup.merge_litellm_metadata(
        kwargs.get("litellm_params") or kwargs
    )


def _identity(kwargs):
    metadata = _metadata(kwargs)
    return (metadata.get("user_api_key_metadata") or {}).get("lifeworld_dump")


def _record(identity, kind, **data):
    if identity is None:
        return
    append_event(
        state_root(),
        {key: identity[key] for key in ("trial", "principal", "model")},
        identity["request_id"],
        kind,
        **{key: _plain(value) for key, value in data.items()},
    )


async def _record_async(identity, kind, **data):
    if identity is not None:
        await dump_writer.run(
            _record, identity, kind, ordering_key=identity["request_id"], **data
        )


def _provider_request(identity, model, call_id, snapshot):
    size = len(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode())
    _record(
        identity,
        "provider_request",
        attempt_id=str(uuid4()),
        litellm_call_id=call_id,
        provider_model=model,
        provider_request_bytes_lower_bound=size,
        measurement="compact_json_lower_bound",
        request=snapshot,
    )
    provider_bodies.record_size(call_id, size)


# Output budgets an upstream rejected with an explicit numeric bound (I-7).
# A provider route can tighten its max output (R191: the MaaS route briefly
# accepted at most 12288 while the model declared 131072). The bound is learned
# per (worker, model) from the 400 and applied to later requests; the failed
# request is returned as a retryable 503 so the client resends it once.
_OUTPUT_BUDGET_FIELDS = ("max_completion_tokens", "max_tokens", "max_output_tokens")
_OUTPUT_BUDGET_BOUND = re.compile(
    r"(max_completion_tokens|max_tokens|max_output_tokens)\b[^0-9]{0,200}?"
    r"(?:<=|less than or equal to|at most|maximum(?: value)? (?:is|of)|must be (?:<=|at most)|up to)\s*"
    r"(\d{3,7})",
    re.IGNORECASE | re.DOTALL,
)
output_budget_caps: dict[str, int] = {}


def output_budget_bound(error) -> int | None:
    """The numeric output-token upper bound named by a provider 400, if any."""
    if getattr(error, "status_code", None) != 400:
        return None
    match = _OUTPUT_BUDGET_BOUND.search(str(error) or "")
    if match is None:
        return None
    bound = int(match.group(2))
    return bound if bound > 0 else None


def clamp_output_budget(data, model) -> dict | None:
    """Lower every output-token field above the learned cap for ``model``."""
    cap = output_budget_caps.get(model)
    if cap is None or not isinstance(data, dict):
        return None
    changed = {}
    for field in _OUTPUT_BUDGET_FIELDS:
        value = data.get(field)
        if type(value) is int and value > cap:
            changed[field] = {"requested": value, "clamped": cap}
            data[field] = cap
    return changed or None


def _error(error):
    result = {
        "type": type(error).__name__,
        "status_code": getattr(error, "status_code", None),
        "category": getattr(error, "category", None),
        "rate_limit_type": getattr(error, "rate_limit_type", None),
    }
    if isinstance(error, ModelOutputToolError):
        result.update(error.evidence(), stage="namespace")
    return result


async def _record_output_rejection(identity, error):
    await _record_async(
        identity,
        "model_output_rejected",
        response_mode=error.response_mode,
        error=_error(error),
        provider_output=deepcopy(_plain(error.provider_output)),
        mapping=deepcopy(error.mapping),
    )


def _compaction_output_floors() -> dict[str, int]:
    """Minimum compaction output budget for reasoning models (v3.7).

    DSH hardcodes ``max_tokens=8192`` for context compaction turns; heavy
    reasoning models (e.g. HY4) exhaust 8192 tokens inside thinking before
    emitting the summary. Raising compaction turns to ``min(32768, max_out)``
    lets compaction finish cleanly without changing normal turns.
    """
    from .registry import registered_models

    try:
        root = state_root()
    except KeyError:
        return {}
    floors = {}
    for row in registered_models(root):
        info = row.get("model_info") or {}
        caps = info.get("harness_capabilities") or {}
        max_out = info.get("max_output_tokens")
        if (
            caps.get("send_reasoning_content")
            and type(max_out) is int
            and max_out >= 32768
        ):
            floors[row["model_name"]] = min(32768, max_out)
    return floors


_COMPACTION_MARKER = "You are now acting as a compaction engine for this AI coding assistant"


def _is_compaction_turn(data) -> bool:
    if not isinstance(data, dict):
        return False
    messages = data.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return False
    content = last.get("content")
    if isinstance(content, str):
        return _COMPACTION_MARKER in content
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and isinstance(part.get("text"), str)
            and _COMPACTION_MARKER in part["text"]
            for part in content
        )
    return False


def raise_compaction_output_budget(data, model, floors=None) -> dict | None:
    """Raise undersized compaction ``max_tokens`` for reasoning models."""
    if not _is_compaction_turn(data):
        return None
    floor = (floors if floors is not None else _compaction_output_floors()).get(model)
    if floor is None:
        return None
    learned_cap = output_budget_caps.get(model)
    if learned_cap is not None:
        floor = min(floor, learned_cap)
    changed = {}
    for field in ("max_tokens", "max_completion_tokens"):
        value = data.get(field)
        if type(value) is int and 0 < value < floor:
            changed[field] = {"requested": value, "raised": floor}
            data[field] = floor
    return changed or None


def normalize_provider_messages(data) -> list[str] | None:
    """Fix OpenAI-format message quirks rejected by strict upstreams (e.g. Gemini):

    1. Non-leading ``role="system"`` messages (e.g. Claude Code's trailing
       task-tool reminders) are hoisted by Gemini adapters into systemInstruction,
       leaving the conversation ending on a model turn (400). Rewriting
       non-leading system reminders to ``role="user"`` preserves their content
       and keeps turn alternation valid.
    2. Empty text parts (``{"type": "text", "text": ""}``) inside list ``content``
       (e.g. Codex Responses->Chat translation alongside ``tool_calls``) serialize
       to uninitialized Gemini ``Part.data`` protobufs (400). Strip empty text
       parts; if nothing remains on a ``tool_calls`` turn, omit ``content``.
    """
    if not isinstance(data, dict):
        return None
    messages = data.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    seen_non_system = False
    new_messages = None
    reasons: list[str] = []

    def ensure_copy():
        nonlocal new_messages
        if new_messages is None:
            new_messages = list(messages)

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            seen_non_system = True
            continue
        role = msg.get("role")
        updated = None
        if role == "system":
            if seen_non_system:
                updated = dict(msg)
                updated["role"] = "user"
                if "non_leading_system_to_user" not in reasons:
                    reasons.append("non_leading_system_to_user")
        else:
            seen_non_system = True

        content = (updated or msg).get("content")
        if isinstance(content, list):
            filtered = [
                part
                for part in content
                if not (
                    isinstance(part, dict)
                    and part.get("type") in ("text", "output_text", "input_text")
                    and part.get("text") == ""
                )
            ]
            if len(filtered) != len(content):
                if filtered:
                    updated = dict(updated or msg)
                    updated["content"] = filtered
                    if "empty_text_parts_stripped" not in reasons:
                        reasons.append("empty_text_parts_stripped")
                elif (updated or msg).get("tool_calls"):
                    updated = dict(updated or msg)
                    updated.pop("content", None)
                    if "empty_text_parts_stripped" not in reasons:
                        reasons.append("empty_text_parts_stripped")

        if updated is not None:
            ensure_copy()
            new_messages[idx] = updated

    if new_messages is None:
        return None
    data["messages"] = new_messages
    return reasons


def omit_empty_tool_declaration(data):
    """An empty ``tools`` list declares no tools; several OpenAI-compatible
    upstreams reject it with a 400 (R191: Codex compaction turns on the Vision
    route). Omitting it, and the ``tool_choice`` that can only refer to it, has
    the same meaning. The client request is archived unchanged; the routed
    event records exactly which provider fields were omitted.
    """
    if not isinstance(data, dict) or data.get("tools") != []:
        return None
    omitted = ["tools"]
    del data["tools"]
    if "tool_choice" in data:
        del data["tool_choice"]
        omitted.append("tool_choice")
    if "parallel_tool_calls" in data:
        del data["parallel_tool_calls"]
        omitted.append("parallel_tool_calls")
    return omitted


class ModelDump(CustomLogger):
    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        from lifeworld.model_service.provider_transport import provider_transport

        identity = _identity(kwargs)
        if identity is None:
            return None
        # Protocol translation (e.g. Responses -> Chat Completions for Codex)
        # runs after the client-stage hook and re-materialises tools=[]; omit it
        # again on the request actually sent to the provider (R193c: Vision+codex).
        kwargs = dict(kwargs)
        omitted = omit_empty_tool_declaration(kwargs)
        msg_norm = normalize_provider_messages(kwargs)
        if omitted or msg_norm:
            await _record_async(
                identity, "provider_request_normalized",
                litellm_call_id=kwargs.get("litellm_call_id"),
                **({"omitted": omitted} if omitted else {}),
                **({"messages": msg_norm} if msg_norm else {}),
            )
            omitted = omitted or msg_norm
        stops_added = apply_provider_stop(kwargs, _stop_sequences().get(identity["model"]))
        if stops_added:
            await _record_async(
                identity, "provider_stop_applied",
                litellm_call_id=kwargs.get("litellm_call_id"), stop=stops_added,
            )
            omitted = omitted or ["provider_stop_applied"]
        raised = raise_compaction_output_budget(kwargs, identity["model"])
        if raised:
            await _record_async(
                identity, "compaction_budget_raised",
                litellm_call_id=kwargs.get("litellm_call_id"), fields=raised,
            )
            omitted = omitted or ["compaction_budget_raised"]
        clamped = clamp_output_budget(kwargs, identity["model"])
        if clamped:
            await _record_async(
                identity, "output_budget_clamped",
                litellm_call_id=kwargs.get("litellm_call_id"), fields=clamped,
            )
            omitted = omitted or ["output_budget_clamped"]
        limit = _request_limits().get(identity["model"])
        client = provider_transport.bind(
            identity=identity,
            call_id=kwargs.get("litellm_call_id"),
            limit=limit,
            record=self._wire_request,
            record_response=_record_async,
        )
        # The two maintained provider families accept different client types.
        # OpenAI SDK clients use litellm.aclient_session (bound above); native
        # Anthropic uses AsyncHTTPHandler, including protocol translations.
        if kwargs.get("model", "").startswith("anthropic/") or (
            kwargs.get("model", "").startswith("deepseek/")
            and call_type in {"anthropic_messages", "aanthropic_messages"}
        ):
            if kwargs.get("client") not in (None, client):
                raise ValueError("provider requires the managed HTTP transport")
            return {**kwargs, "client": client}
        return kwargs if omitted else None

    async def _wire_request(self, identity, call_id, size, digest, limit):
        await dump_writer.run(
            provider_bodies.record_size,
            call_id,
            size,
            ordering_key=identity["request_id"],
        )
        await _record_async(
            identity,
            "provider_wire_request",
            litellm_call_id=call_id,
            provider_request_bytes=size,
            sha256=digest,
            max_request_bytes=limit,
            admitted=limit is None or size <= limit,
            measurement="httpx_encoded_body",
        )

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        from lifeworld.model_service.image_window import apply_image_policy

        identity = user_api_key_dict.metadata.get("lifeworld_dump")
        omitted = omit_empty_tool_declaration(data)
        effective, image_stats = apply_image_policy(data)
        if image_stats is not None:
            data.update(effective)
        await _record_async(
            identity,
            "routed",
            litellm_call_id=data.get("litellm_call_id"),
            call_type=call_type,
            **({"provider_request_normalized": omitted} if omitted else {}),
            **({"image_window_applied": image_stats} if image_stats else {}),
        )
        return data if (omitted or image_stats) else None

    def log_pre_api_call(self, model, messages, kwargs):
        if _identity(kwargs) is None:
            return
        if kwargs.get(LITELLM_LOGGING_NO_UPSTREAM_LLM_CALL):
            return
        request = kwargs.get("additional_args", {}).get("complete_input_dict")
        if not isinstance(request, dict):
            raise ValueError("provider adapter did not expose its effective request")
        # LiteLLM currently dispatches only the synchronous provider-input hook.
        # Snapshot before returning; the adapter may reuse/mutate its request.
        # The next async dump hook awaits the same ordered worker.
        snapshot = deepcopy(request)
        dump_writer.submit(
            _provider_request,
            _identity(kwargs),
            model,
            kwargs.get("litellm_call_id"),
            snapshot,
            ordering_key=_identity(kwargs)["request_id"],
        )

    async def async_post_call_failure_hook(
        self, request_data, original_exception, user_api_key_dict, traceback_str=None
    ):
        if isinstance(original_exception, ModelOutputToolError):
            try:
                await _record_output_rejection(
                    user_api_key_dict.metadata.get("lifeworld_dump"), original_exception
                )
            except Exception as error:
                # LiteLLM suppresses non-HTTP failures in failure callbacks.
                # A rejected output is attributable only after durable evidence.
                raise HTTPException(
                    503,
                    {
                        "type": "evidence_write_failed",
                        "message": "Model output evidence could not be saved.",
                    },
                ) from error
        status = getattr(original_exception, "status_code", None)
        size = await dump_writer.run(
            provider_bodies.pop,
            request_data.get("litellm_call_id"),
            ordering_key=(user_api_key_dict.metadata.get("lifeworld_dump") or {}).get(
                "request_id"
            ),
        )
        limit = _request_limits().get(request_data.get("model"))
        from lifeworld.model_service.image_window import (
            is_image_limit_error,
            tighten_model_image_cap,
        )

        # Providers reject an oversized body or >50 images with an arbitrary 400.
        # Normalize both to standard 413 and tighten the per-model image cap so
        # the client's next retry succeeds cleanly.
        oversized = status in (400, 413) and None not in (size, limit) and size > limit
        image_overflow = status == 400 and is_image_limit_error(original_exception)
        if oversized or status == 413 or image_overflow:
            tighten_model_image_cap(request_data.get("model"))
        await _record_async(
            user_api_key_dict.metadata.get("lifeworld_dump"),
            "cancelled" if status == 499 else "failure",
            error=_error(original_exception),
            **({"provider_request_bytes": size} if size is not None else {}),
        )
        if oversized or image_overflow:
            return HTTPException(
                status_code=413,
                detail={
                    "type": "request_too_large",
                    "message": (
                        "Request exceeded provider image limit; image window tightened for retry."
                        if image_overflow
                        else f"Request exceeds the maximum size of {limit} bytes."
                    ),
                },
            )
        bound = output_budget_bound(original_exception)
        model = (user_api_key_dict.metadata.get("lifeworld_dump") or {}).get(
            "model"
        ) or request_data.get("model")
        if bound is not None and model and output_budget_caps.get(model) != bound:
            # Learn the provider's bound; the client's resend is clamped in the
            # deployment hook. A model-service fault, not an agent API error.
            output_budget_caps[model] = bound
            await _record_async(
                user_api_key_dict.metadata.get("lifeworld_dump"),
                "output_budget_clamped",
                litellm_call_id=request_data.get("litellm_call_id"),
                learned_bound=bound,
            )
            return HTTPException(
                status_code=503,
                detail={
                    "type": "output_budget_clamped",
                    "message": (
                        f"Upstream accepts at most {bound} output tokens; "
                        "the request will be resent with that budget."
                    ),
                },
            )
        return None

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        if _identity(kwargs) is not None:
            await dump_writer.run(
                self._success,
                kwargs,
                response_obj,
                ordering_key=_identity(kwargs)["request_id"],
            )

    def _success(self, kwargs, response_obj):
        provider_bodies.pop(kwargs.get("litellm_call_id"))
        response = _plain(response_obj)
        standard = kwargs.get("standard_logging_object") or {}
        pricing = standard.get("model_map_information") or {}
        mapped = pricing.get("model_map_value") or {}
        rates = model_cost.get(mapped.get("key"), {})
        priced = all(
            rates.get(key) is not None
            for key in ("input_cost_per_token", "output_cost_per_token")
        )
        cost = kwargs.get("response_cost") if priced else None
        metadata = _metadata(kwargs)
        cancelled = metadata.get("client_disconnected") is True
        _record(
            _identity(kwargs),
            "cancelled" if cancelled else "success",
            response=response,
            usage=None
            if cancelled or kwargs.get("stream")
            else normalized_usage(
                response.get("usage") if isinstance(response, dict) else None
            ),
            cost_usd=None if cancelled else cost,
            pricing_model=pricing.get("model_map_key"),
            litellm_call_id=kwargs.get("litellm_call_id"),
        )

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        exception = kwargs.get("exception")
        await _record_async(
            _identity(kwargs),
            "provider_failure",
            error=_error(exception),
            litellm_call_id=kwargs.get("litellm_call_id"),
        )

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict, response, request_data
    ):
        identity = user_api_key_dict.metadata.get("lifeworld_dump")
        delivery = "complete"
        usage = {}
        terminal = False
        decoder = StreamEvents()
        failure = None
        stage = "upstream"
        delivered = False
        from .stream_batches import StreamBatches

        batches = StreamBatches(response)
        iterator = batches.__aiter__()

        async def record_chunk(chunk):
            nonlocal stage, terminal
            stage = "evidence"
            if isinstance(chunk, bytes):
                await _record_async(
                    identity,
                    "stream_bytes",
                    encoding="base64",
                    data=base64.b64encode(chunk).decode("ascii"),
                )
            stage = "decode"
            value = decoder.decode(chunk)
            stage = "evidence"
            await _record_async(identity, "stream", event=value)
            stage = "parse"
            objects = decoder.feed(value)
            terminal = terminal or decoder.done
            for item in objects:
                if item.get("type") == "message_start":
                    usage.update(item.get("message", {}).get("usage") or {})
                usage.update(item.get("usage") or {})
                if item.get("type") == "response.completed":
                    usage.update(item.get("response", {}).get("usage") or {})
                terminal = (
                    terminal
                    or item.get("type") in {"message_stop", "response.completed"}
                    or any(
                        choice.get("finish_reason") is not None
                        for choice in item.get("choices", [])
                    )
                )

        try:
            async for chunk in iterator:
                await record_chunk(chunk)
                delivered = delivered or bool(chunk)
                yield chunk
                stage = "upstream"
            stage = "decode"
            decoder.finish()
            stage = "protocol"
            if not terminal:
                raise ValueError("stream ended before a protocol terminal event")
        except (asyncio.CancelledError, GeneratorExit):
            delivery = "cancelled"
            failure = {"category": "client_cancelled", "stage": stage}
            raise
        except BaseException as error:
            delivery = "failed"
            if isinstance(error, ModelOutputToolError):
                try:
                    await _record_output_rejection(identity, error)
                except (asyncio.CancelledError, GeneratorExit):
                    delivery = "cancelled"
                    failure = {"category": "client_cancelled", "stage": "evidence"}
                    raise
                except BaseException as evidence_error:
                    failure = {
                        **_error(evidence_error),
                        "stage": "evidence",
                        "category": "evidence_write_failed",
                    }
                    raise
                stage = "namespace"
            if not delivered and stage in {"upstream", "protocol"}:
                from .stream_admission import stream_admission_state

                admission = stream_admission_state.get()
                if admission is not None:
                    admission["empty_failure"] = True
            failure = {
                **_error(error),
                "stage": stage,
                "category": getattr(error, "category", None)
                or {
                    "decode": "invalid_stream_encoding_or_frame",
                    "parse": "invalid_stream_frame",
                    "protocol": "upstream_premature_eof",
                    "evidence": "evidence_write_failed",
                    "upstream": "upstream_stream_failed",
                    "namespace": "namespace_protocol_error",
                }[stage],
            }
            raise
        finally:

            async def finish_stream():
                await iterator.aclose()
                while batches.pending:
                    # Preserve received, unpublished bytes before the terminal
                    # receipt. Native cancellation must never become success.
                    await record_chunk(batches.take())
                norm_usage = (
                    normalized_usage(usage) if terminal and not decoder.invalid else None
                )
                await _record_async(
                    identity,
                    "stream_closed",
                    delivery=delivery,
                    error=failure,
                    terminal=terminal,
                    parse_complete=not decoder.invalid
                    and not decoder.utf8.getstate()[0]
                    and (delivery != "complete" or not decoder.buffer.strip()),
                    usage=norm_usage,
                )
                if isinstance(norm_usage, dict):
                    from .request_admission import reconcile_request_tokens

                    billed = sum(
                        int(norm_usage.get(k) or 0)
                        for k in (
                            "input_tokens",
                            "cache_read_tokens",
                            "cache_creation_tokens",
                            "output_tokens",
                        )
                    )
                    await reconcile_request_tokens(billed)

            # Starlette cancels a stream with an AnyIO scope. Its cancellation
            # repeats at *every* await, including this finally block; shielding
            # only individual admitted disk writes leaves stream_closed absent.
            # Keep the same shared Agent/Actor evidence path and give teardown
            # an independent finite budget, without continuing model inference.
            cleanup = asyncio.create_task(finish_stream())
            loop = asyncio.get_running_loop()
            deadline = loop.time() + STREAM_CLEANUP_TIMEOUT_SEC
            recancelled = False
            with anyio.CancelScope(shield=True):
                while not cleanup.done():
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        cleanup.cancel()
                        _retain_stream_cleanup(cleanup)
                        raise TimeoutError("model stream evidence cleanup timed out")
                    try:
                        # wait_for/asyncio.timeout would join cancellation and
                        # could wait forever on finish_io's admitted disk write.
                        await asyncio.wait({cleanup}, timeout=remaining)
                    except asyncio.CancelledError:
                        recancelled = True
                cleanup.result()
            if recancelled:
                raise asyncio.CancelledError


model_dump = ModelDump()
