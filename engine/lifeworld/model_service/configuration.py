from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import yaml

from lifeworld.model_service.dump import register_identity, write_json

ENDPOINT_PROTOCOLS = {
    "/v1/messages": "anthropic",
    "/v1/chat/completions": "openai",
    "/v1/responses": "responses",
}


def model_token_limits(model_info: dict) -> dict[str, int] | None:
    """Return explicitly configured native context and output budgets."""
    fields = ("max_input_tokens", "max_output_tokens")
    if not any(key in model_info for key in fields):
        return None
    context, output = (model_info.get(key) for key in fields)
    if (
        type(context) is not int
        or type(output) is not int
        or context <= 0
        or output <= 0
        or output >= context
    ):
        raise ValueError(
            "model token limits require positive max_input_tokens and "
            "max_output_tokens with room for input"
        )
    return {"context_window": context, "max_output_tokens": output}


def native_model_settings(model: dict) -> dict:
    """Non-secret native settings from the same catalog used by main agents.

    32000 is the native Claude generation budget used by the main runtime;
    respect a smaller declared model cap. A short visible NPC reply is not a
    reason to cap reasoning and reply together at 2048 tokens.
    """
    info = model["model_info"]
    limits = model_token_limits(info)
    capabilities = info.get("harness_capabilities")
    if limits is None or not isinstance(capabilities, dict):
        raise ValueError(
            "native participant model requires declared limits and capabilities"
        )
    vision = capabilities.get("supports_vision")
    if type(vision) is not bool:
        raise ValueError(
            "native participant model requires an explicit vision capability"
        )
    params = model.get("litellm_params", {})
    extra = params.get("extra_body", {})
    if not isinstance(extra, dict):
        raise ValueError("model extra_body must be an object")
    thinking = extra.get("thinking", params.get("thinking"))
    output = min(limits["max_output_tokens"], 32000)
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        budget = thinking.get("budget_tokens")
        if type(budget) is not int or budget <= 0:
            raise ValueError("enabled thinking requires a positive token budget")
        output = min(limits["max_output_tokens"], max(output, budget + 4096))
        if budget >= output:
            raise ValueError("thinking budget leaves no room for a native reply")
    # The model route remains responsible for delivering this declaration to
    # its provider. Do not invent an Actor-only SDK setting that disappears
    # during native request generation.
    return {
        "context_window": limits["context_window"],
        "max_output_tokens": output,
        "supports_vision": vision,
        "thinking": thinking,
    }


def configured_models(path: Path) -> list[dict]:
    value = yaml.safe_load(path.read_text())
    if not isinstance(value, dict) or set(value) != {"model_list"}:
        raise ValueError(
            "model configuration must declare a standard LiteLLM model_list"
        )
    rows = value["model_list"]
    return validate_models(rows)


def validate_models(rows: list[dict]) -> list[dict]:
    """Validate the same controller model definitions from YAML or registry."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("model_list must not be empty")
    names = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("litellm_params"), dict)
            or not isinstance(row.get("model_info"), dict)
        ):
            raise ValueError(
                "Each model requires model_name, litellm_params and model_info"
            )
        name = row.get("model_name")
        params = row.get("litellm_params", {})
        endpoints = row.get("model_info", {}).get("supported_endpoints")
        if not isinstance(name, str) or not name or "*" in name or name in names:
            raise ValueError("models require distinct explicit names")
        names.add(name)
        if not isinstance(params.get("model"), str) or "/" not in params["model"]:
            raise ValueError("model requires a standard provider/model identifier")
        if not isinstance(params.get("api_key"), str) or not params[
            "api_key"
        ].startswith("os.environ/"):
            raise ValueError(
                "model credentials must use a controller environment reference"
            )
        if (
            not isinstance(endpoints, list)
            or not endpoints
            or any(p not in ENDPOINT_PROTOCOLS for p in endpoints)
        ):
            raise ValueError(
                "model supported_endpoints must explicitly declare client protocols"
            )
        limit = row["model_info"].get("max_request_bytes")
        model_token_limits(row["model_info"])
        capabilities = row["model_info"].get("harness_capabilities")
        if capabilities is not None and (
            not isinstance(capabilities, dict)
            or set(capabilities)
            != {"supports_vision", "send_reasoning_content", "force_string_serializer"}
            or any(type(value) is not bool for value in capabilities.values())
            or capabilities["supports_vision"]
            and capabilities["force_string_serializer"]
        ):
            raise ValueError("invalid model harness serialization capabilities")
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("model max_request_bytes must be a positive integer")
        if limit is not None and params["model"].split("/", 1)[0] not in {
            "anthropic",
            "custom_openai",
        }:
            raise ValueError(
                "byte-limited models require a verified anthropic or custom_openai HTTP adapter"
            )
        stops = row["model_info"].get("provider_stop_sequences")
        if stops is not None and (
            not isinstance(stops, list)
            or not stops
            or len(stops) > 4
            or any(not isinstance(item, str) or not item for item in stops)
        ):
            raise ValueError("model provider_stop_sequences must be 1-4 non-empty strings")
    return rows


def visible_model_name(row: dict) -> str:
    """The model name a client (and so the agent) may see for one alias.

    Platform aliases (e.g. ``eval-alias``) are experiment names;
    the agent sees the public upstream name the provider serves
    (``custom_openai/example-model`` -> ``example-model``). The gateway maps this
    name back to the trial's bound alias, so routing, accounting and evidence
    stay keyed by the alias.
    """
    provider_model = str((row.get("litellm_params") or {}).get("model") or "")
    name = provider_model.split("/", 1)[1] if "/" in provider_model else provider_model
    return name or row["model_name"]


def provider_stop_sequences(models: list[dict]) -> dict[str, list[str]]:
    """Upstream end tokens the provider emits as plain text, by model name.

    Some open-weight models may leak special end tokens such as ``<|endofassistant|>``
    (even with ``skip_special_tokens``) and interleave them inside a tool call. The
    gateway sends these as ``stop`` and strips any that still leak.
    """
    return {
        row["model_name"]: list(row["model_info"]["provider_stop_sequences"])
        for row in models
        if row["model_info"].get("provider_stop_sequences")
    }


def request_byte_limits(models: list[dict]) -> dict[str, int]:
    """Upstream request-body limits the provider enforces, by model name."""
    return {
        row["model_name"]: row["model_info"]["max_request_bytes"]
        for row in models
        if "max_request_bytes" in row["model_info"]
    }


def configured_model_catalog(
    directory: Path, *, include: list[str] | None = None
) -> list[dict]:
    """Load one standard LiteLLM YAML definition per explicitly named alias."""
    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise ValueError(f"model catalog directory is unavailable: {directory}")
    if any(
        path.suffix in {".env", ".json", ".yml"}
        for path in directory.iterdir()
        if path.is_file()
    ):
        raise ValueError("Model catalog supports only .yaml definitions")
    files = sorted(directory.glob("*.yaml"))
    if not files:
        raise ValueError("model catalog contains no YAML definitions")
    rows = {}
    for path in files:
        models = configured_models(path)
        if len(models) != 1 or models[0]["model_name"] != path.stem:
            raise ValueError(
                f"{path.name} must define exactly its filename model alias"
            )
        row = models[0]
        if row["model_name"] in rows:
            raise ValueError(f"duplicate model alias: {row['model_name']}")
        rows[row["model_name"]] = row
    if include is not None:
        if not include or len(set(include)) != len(include):
            raise ValueError("selected model aliases must be nonempty and unique")
        unknown = sorted(set(include) - set(rows))
        if unknown:
            raise ValueError(f"unknown model aliases: {unknown}")
        return [rows[name] for name in include]
    return list(rows.values())


def model_digest(row: dict) -> str:
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def prepare_service(
    root: Path, models: list[dict], *, default_model: str, litellm_revision: str
) -> None:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_json(root / "models.json", models)
    hooks = root / "hooks.py"
    hooks.write_text(
        "from lifeworld.model_service.auth import authenticate\n"
        "from lifeworld.model_service.callback import model_dump\n"
        "from lifeworld.model_service.scheduling import actor_admission\n"
    )
    hooks.chmod(0o600)
    config = {
        "model_list": models,
        "litellm_settings": {
            "callbacks": ["hooks.actor_admission", "hooks.model_dump"],
            "drop_params": False,
            "modify_params": False,
        },
        "general_settings": {
            "custom_auth": "hooks.authenticate",
            "cancel_on_disconnect": True,
        },
        "router_settings": {
            "routing_strategy": "usage-based-routing-v2",
            "enable_pre_call_checks": True,
            # Local TPM/RPM retries recheck within five seconds. Allow several
            # quota windows; provider Retry-After headers retain their meaning.
            "num_retries": 2,
            "retry_after": 1,
            "retry_policy": {
                "BadRequestErrorRetries": 0,
                "AuthenticationErrorRetries": 0,
                "ContentPolicyViolationErrorRetries": 0,
                "RateLimitErrorRetries": 60,
                "TimeoutErrorRetries": 4,
                "InternalServerErrorRetries": 5,
            },
            "fallbacks": [],
            "context_window_fallbacks": [],
            "content_policy_fallbacks": [],
        },
    }
    path = root / "litellm.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    path.chmod(0o600)
    write_json(
        root / "provenance.json",
        {
            "service": "litellm",
            "revision": litellm_revision,
            "dump_sources": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(Path(__file__).parent.glob("*.py"))
            },
            "models": [
                {
                    "model_name": row["model_name"],
                    "provider_model": row["litellm_params"]["model"],
                    "digest": model_digest(row),
                }
                for row in models
            ],
        },
    )
    token = register_identity(
        root, trial="preflight", principal="preflight", model=default_model
    )
    descriptor = os.open(
        root / "preflight.key", os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600
    )
    with os.fdopen(descriptor, "w") as stream:
        stream.write(token)
