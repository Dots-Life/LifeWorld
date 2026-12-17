"""Engine RPC client for a controller-owned native participant harness.

No provider-format parsing or model decision regeneration lives in the Engine.
Only identified tool calls are transported to the Engine's transaction thread.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Protocol

from .rpc_limits import MAX_PARTICIPANT_RPC_BYTES

DEFAULT_ACTOR_MODEL_PROFILE = "default"
# Match the native harness's bounded eight model responses. The shared gateway
# bounds each response at 600 seconds; a whole multi-tool event is not a single
# model request. The controller additionally caps turns by the Trial budget.
DEFAULT_ACTOR_MODEL_TIMEOUT_SEC = 8 * 600
PARTICIPANT_RPC_GRACE_SEC = 35
_PROFILE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


class ActorModelError(RuntimeError):
    code = "actor_harness_error"

    def __init__(self, message, *, code=None):
        super().__init__(message)
        if code is not None:
            self.code = code

    def failure(self):
        if self.code == "actor_trial_cancelled":
            return {
                "status": "CANCELLED",
                "code": self.code,
                "owner": "controller",
                "phase": "actor_inference",
                "message": str(self),
            }
        if self.code == "human_input_timeout":
            return {
                "status": "EXPIRED",
                "code": self.code,
                "owner": "human_user",
                "phase": "user_interaction",
                "message": str(self),
            }
        return {
            "status": "MODEL_SERVICE_FAULTED",
            "code": self.code,
            "owner": "model_service",
            "phase": "actor_inference",
            "message": str(self),
        }


class ActorModelHTTPError(ActorModelError):
    code = "actor_harness_http_error"


class ActorModelResponseError(ActorModelError):
    code = "actor_harness_response_invalid"


class ActorModelClient(Protocol):
    def run_turn(self, request: dict, execute) -> dict: ...


class UnconfiguredActorModelClient:
    def run_turn(self, request, execute):
        raise ActorModelError("actor harness service is not configured")


class RuntimeActorModelClient:
    def __init__(
        self,
        *,
        protocol,
        base_url,
        model,
        api_key,
        auth_token="",
        timeout_sec=DEFAULT_ACTOR_MODEL_TIMEOUT_SEC,
        max_request_bytes=MAX_PARTICIPANT_RPC_BYTES,
    ):
        if protocol != "anthropic":
            raise ValueError(
                "Claude participant harness requires the anthropic gateway protocol"
            )
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self.model = model
        self.token = auth_token or api_key
        if timeout_sec is not None and (
            type(timeout_sec) is not int or timeout_sec <= 0
        ):
            raise ValueError(
                "actor harness timeout_sec must be a positive integer or null"
            )
        self.timeout_sec = timeout_sec
        self.max_request_bytes = int(max_request_bytes)
        if not 0 < self.max_request_bytes <= MAX_PARTICIPANT_RPC_BYTES:
            raise ValueError("actor harness limit must be positive and at most 8 MiB")

    def _rpc(self, method, path, body, deadline):
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        if raw is not None and len(raw) > self.max_request_bytes:
            raise ActorModelError(
                "actor harness RPC input exceeds the configured limit",
                code="actor_harness_input_too_large",
            )
        for attempt in range(4):
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise ActorModelError(
                    "actor harness turn timed out", code="actor_harness_timeout"
                )
            request = urllib.request.Request(
                self.base_url + "/participants" + path,
                data=raw,
                method=method,
                headers={
                    "Authorization": "Bearer " + self.token,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=30 if left is None else min(left, 30)
                ) as response:
                    value = json.loads(response.read(4 * 1024 * 1024 + 1))
                if not isinstance(value, dict):
                    raise TypeError("RPC response must be an object")
                return value
            except urllib.error.HTTPError as error:
                if error.code not in {502, 503, 504} or attempt == 3:
                    detail = error.read(8192 if error.code == 409 else 2048).decode(
                        errors="replace"
                    )
                    if error.code == 409:
                        try:
                            rejection = json.loads(detail)
                        except ValueError:
                            rejection = None
                        closed = (
                            rejection.get("detail")
                            if isinstance(rejection, dict)
                            else None
                        )
                        if (
                            isinstance(closed, dict)
                            and closed.get("code") == "participant_turn_closed"
                        ):
                            terminal = closed.get("error")
                            if (
                                set(closed) != {"code", "status", "error"}
                                or closed["status"] not in {"failed", "cancelled"}
                                or not isinstance(terminal, dict)
                                or set(terminal) != {"code", "message"}
                                or not all(
                                    isinstance(v, str) and v for v in terminal.values()
                                )
                            ):
                                raise ActorModelResponseError(
                                    "invalid participant terminal rejection"
                                ) from error
                            raise ActorModelError(
                                terminal["message"], code=terminal["code"]
                            ) from error
                        if closed == "participant owner has been closed":
                            # Older participant services report a retired
                            # owner as a bare string (v3.6 I-13).
                            raise ActorModelError(
                                closed, code="actor_trial_cancelled"
                            ) from error
                    raise ActorModelHTTPError(
                        f"participant RPC HTTP {error.code}: {detail[:2048]}",
                        code="actor_harness_transport_error"
                        if error.code in {502, 503, 504}
                        else "actor_harness_http_error",
                    ) from error
            except (OSError, urllib.error.URLError) as error:
                if attempt == 3:
                    raise ActorModelHTTPError(
                        f"participant RPC transport failed: {type(error).__name__}",
                        code="actor_harness_transport_error",
                    ) from error
            except ValueError as error:
                raise ActorModelResponseError(
                    "invalid participant RPC response"
                ) from error
            backoff = 0.25 * (attempt + 1)
            time.sleep(
                backoff
                if deadline is None
                else min(backoff, max(0, deadline - time.monotonic()))
            )
        raise AssertionError("unreachable")

    def run_turn(self, request, execute):
        # The controller owns the entire multi-request turn deadline. Allow
        # time to receive its terminal receipt instead of racing its timer.
        deadline = (
            None
            if self.timeout_sec is None
            else time.monotonic() + self.timeout_sec + PARTICIPANT_RPC_GRACE_SEC
        )
        state = self._rpc(
            "POST", "/turns", {**request, "timeout_sec": self.timeout_sec}, deadline
        )
        path = "/turns/" + request["turn_id"]
        try:
            while state["status"] == "running":
                for call in state["calls"]:
                    # Revalidate ownership before each admitted operation; a
                    # queued parallel batch must not start new business work
                    # after the controller has retired its Trial budget.
                    state = self._rpc("GET", path, None, deadline)
                    if state["status"] != "running":
                        break
                    result = execute(call)
                    self._rpc(
                        "POST", path + "/calls/" + call["call_id"], result, deadline
                    )
                state = self._rpc("GET", path, None, deadline)
        except Exception as error:
            # Cancellation never replays a turn or its committed operations.
            # The server's own deadline also covers a lost cancellation RPC.
            try:
                self._rpc(
                    "DELETE", path, None, time.monotonic() + PARTICIPANT_RPC_GRACE_SEC
                )
            except ActorModelError as cancel_error:
                error.add_note(f"Participant cancellation failed: {cancel_error}")
            raise
        if state["status"] != "completed":
            error = state["error"] or {}
            raise ActorModelError(
                error.get("message", "native participant turn failed"),
                code=error.get("code", "actor_harness_failed"),
            )
        return state["result"]

    @classmethod
    def from_env(cls, profile: str = "") -> RuntimeActorModelClient | None:
        """Read one profile's configuration, or None if nothing is configured.

        A named profile that is not configured is an error, not a fallback: the
        Task asked for a specific model and silently substituting another would
        make the run something other than what was declared. Only the default
        profile may be absent, which is what an unconfigured smoke world is.
        """
        prefix = actor_model_profile_env_prefix(profile)
        protocol = os.environ.get(f"{prefix}_PROTOCOL", "").strip().lower()
        base_url = os.environ.get(f"{prefix}_BASE_URL", "").strip()
        model = os.environ.get(f"{prefix}_MODEL", "").strip()
        api_key = os.environ.get(f"{prefix}_API_KEY", "").strip()
        auth_token = os.environ.get(f"{prefix}_AUTH_TOKEN", "").strip()
        configured = any((protocol, base_url, model, api_key, auth_token))
        if not configured:
            normalized = str(profile or DEFAULT_ACTOR_MODEL_PROFILE).strip()
            if normalized and normalized != DEFAULT_ACTOR_MODEL_PROFILE:
                raise ValueError(
                    f"actor model profile {normalized!r} is not configured; "
                    f"expected {prefix}_* in the Engine environment"
                )
            return None
        if not protocol or not base_url or not model or not (api_key or auth_token):
            raise ValueError(
                "actor model service requires protocol, base URL, model, and credentials"
            )
        configured_timeout = os.environ.get(
            f"{prefix}_TIMEOUT_SEC", str(DEFAULT_ACTOR_MODEL_TIMEOUT_SEC)
        ).strip()
        return cls(
            protocol=protocol,
            base_url=base_url,
            model=model,
            api_key=api_key,
            auth_token=auth_token,
            timeout_sec=None if configured_timeout == "0" else int(configured_timeout),
            max_request_bytes=int(
                os.environ.get(
                    f"{prefix}_MAX_REQUEST_BYTES", str(MAX_PARTICIPANT_RPC_BYTES)
                )
            ),
        )


def actor_model_client_from_env(profile: str = "") -> ActorModelClient:
    """Resolve the client one actor should use, by declared profile name.

    A Task names a profile -- `default`, or something like `budget` -- and the
    controller decides what that name resolves to. The name travels in the Task
    Package because which model plays a persona is part of the experiment; the
    endpoint and credentials never do, because they are the controller's.

    An unresolvable profile fails at the first call rather than silently falling
    back to the default: a run where one actor quietly used another actor's model
    is not the experiment anyone declared.
    """
    runtime = RuntimeActorModelClient.from_env(profile)
    if runtime is not None:
        return runtime
    return UnconfiguredActorModelClient()


def actor_model_profile_env_prefix(profile: str) -> str:
    """The environment prefix carrying one profile's resolved configuration.

    `default` keeps the unprefixed names so a single-model deployment needs no
    per-profile configuration at all, and so every existing run keeps working
    without being reconfigured.
    """
    normalized = str(profile or DEFAULT_ACTOR_MODEL_PROFILE).strip()
    if not normalized or normalized == DEFAULT_ACTOR_MODEL_PROFILE:
        return "LIFEWORLD_ACTOR_LLM"
    if not _PROFILE_NAME.fullmatch(normalized):
        raise ValueError(f"invalid actor model profile name: {profile!r}")
    return f"LIFEWORLD_ACTOR_LLM__{normalized.upper().replace('-', '_')}"
