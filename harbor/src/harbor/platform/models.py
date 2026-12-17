"""Model configuration: the LiteLLM model_list the local gateway serves.

Models live in ``models.yaml``; every ``api_key`` is an ``os.environ/NAME``
reference whose value lives in the 0600 ``credentials.env``. The page shows
models and whether each key is set, never key values. A change applies to the
next trial: each trial's gateway reads these files when it starts.

UX parity with the internal platform:
- Bare upstream model names (e.g. ``qwen3-32b``) automatically get
  the ``custom_openai/`` prefix when an OpenAI-compatible ``api_base`` is set.
- Keyless internal endpoints (vLLM / SGLang / Ollama) work out of the box: leave
  API Key empty to use ``os.environ/LIFEWORLD_USER_MODEL_ANONYMOUS_KEY``.
- Users do not need to invent an env-var name: pasting an API Key automatically
  stores it under ``LIFEWORLD_USER_MODEL_<ALIAS>_KEY`` (or a custom ``key_env``
  if explicitly supplied).
- ``custom_openai/`` entries automatically carry ``additional_drop_params``
  (``["reasoning_effort", "client_metadata"]``) and optional
  ``provider_stop_sequences``.
- Every save is validated against ``lifeworld.model_service.configuration``
  before writing ``models.yaml``.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from .experiments import PlatformError
from .i18n import t

ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
ENDPOINTS = ("/v1/messages", "/v1/chat/completions", "/v1/responses")
ANONYMOUS_KEY = "LIFEWORLD_USER_MODEL_ANONYMOUS_KEY"
ANONYMOUS_VALUE = "anonymous"
DEFAULT_DROP_PARAMS = ["reasoning_effort", "client_metadata"]
DEFAULT_MAX_REQUEST_BYTES = 16 * 1024 * 1024
BYTE_LIMITED_PROVIDERS = frozenset({"anthropic", "custom_openai"})


def _key_variable(alias: str) -> str:
    return "LIFEWORLD_USER_MODEL_" + re.sub(r"[^A-Z0-9]", "_", alias.upper()) + "_KEY"


def _env_lines(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line:
                name, _, value = line.partition("=")
                values[name.strip()] = value.strip().strip("'\"")
    return values


def _normalize_upstream(upstream: str, api_base: str, *, lang: str) -> str:
    upstream = upstream.strip()
    if not upstream:
        raise PlatformError(t(lang, "err_missing_upstream"))
    if "/" in upstream:
        return upstream
    if api_base:
        return "custom_openai/" + upstream
    raise PlatformError(t(lang, "err_upstream_needs_base"))


def _parse_stop_sequences(raw, *, lang: str) -> list[str]:
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        items = [line.strip() for line in raw.splitlines() if line.strip()]
    elif isinstance(raw, list):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        raise PlatformError(t(lang, "err_invalid_stops"))
    if len(items) > 4 or any(len(s) > 128 for s in items):
        raise PlatformError(t(lang, "err_invalid_stops"))
    return items


class ModelCatalog:
    def __init__(self, models: Path, credentials: Path):
        self.models = models
        self.credentials = credentials
        self._lock = threading.Lock()

    def _load(self) -> list[dict]:
        if not self.models.is_file():
            return []
        value = yaml.safe_load(self.models.read_text()) or {}
        rows = value.get("model_list") or []
        return [row for row in rows if isinstance(row, dict) and row.get("model_name")]

    def _save(self, rows: list[dict]) -> None:
        self.models.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.models.with_name(f".{self.models.name}.tmp")
        temporary.write_text(yaml.safe_dump({"model_list": rows}, allow_unicode=True, sort_keys=False))
        os.replace(temporary, self.models)

    def list(self) -> list[dict]:
        return self._load()

    def public(self) -> list[dict]:
        secrets = _env_lines(self.credentials)
        rows = []
        for row in self._load():
            params = row.get("litellm_params") or {}
            info = row.get("model_info") or {}
            caps = info.get("harness_capabilities") or {}
            raw_model = str(params.get("model") or "")
            provider = raw_model.split("/", 1)[0] if "/" in raw_model else ""
            display_model = (
                raw_model.split("/", 1)[1]
                if provider == "custom_openai"
                else raw_model
            )
            key_ref = str(params.get("api_key") or "")
            env_name = key_ref.removeprefix("os.environ/") if key_ref.startswith("os.environ/") else ""
            is_anonymous = env_name == ANONYMOUS_KEY
            rows.append({
                "name": row["model_name"],
                "upstream_model": display_model,
                "litellm_model": raw_model,
                "provider": provider or "custom_openai",
                "api_base": params.get("api_base", ""),
                "key_env": "" if is_anonymous else env_name,
                "credential": "anonymous" if is_anonymous else ("set" if (env_name and secrets.get(env_name)) else "unset"),
                "key_set": bool(is_anonymous or (env_name and secrets.get(env_name))),
                "max_parallel_requests": params.get("max_parallel_requests"),
                "max_input_tokens": info.get("max_input_tokens"),
                "max_output_tokens": info.get("max_output_tokens"),
                "supported_endpoints": info.get("supported_endpoints") or [],
                "supports_vision": bool(caps.get("supports_vision")),
                "send_reasoning_content": caps.get("send_reasoning_content", True) is not False,
                "provider_stop_sequences": list(info.get("provider_stop_sequences") or []),
                "extra_body": params.get("extra_body") or {},
            })
        return rows

    def save(self, form: dict, *, original: str | None = None, lang: str = "en") -> dict:
        name = str(form.get("name") or "").strip()
        if not ALIAS.fullmatch(name):
            raise PlatformError(t(lang, "err_invalid_alias"))
        api_base = str(form.get("api_base") or "").strip().rstrip("/")
        if api_base and not re.fullmatch(r"https?://[^\s/$.?#][^\s]*", api_base):
            raise PlatformError(t(lang, "err_invalid_base"))
        upstream = _normalize_upstream(str(form.get("upstream_model") or ""), api_base, lang=lang)
        endpoints = [e for e in form.get("supported_endpoints") or [] if e in ENDPOINTS]
        if not endpoints:
            raise PlatformError(t(lang, "err_missing_protocol"))
        key_env = str(form.get("key_env") or "").strip()
        if key_env and not ENV_NAME.fullmatch(key_env):
            raise PlatformError(t(lang, "err_invalid_key_env"))
        stops = _parse_stop_sequences(form.get("provider_stop_sequences"), lang=lang)

        def integer(key, default, low, high):
            value = form.get(key)
            if value in (None, ""):
                return default
            try:
                value = int(value)
            except (TypeError, ValueError) as error:
                raise PlatformError(f"{key}{t(lang, 'err_must_be_int')}") from error
            if not low <= value <= high:
                raise PlatformError(f"{key}{t(lang, 'err_range')}{low}–{high}")
            return value

        max_input = integer("max_input_tokens", 262144, 1024, 10_000_000)
        max_output = integer("max_output_tokens", min(131072, max(256, max_input // 2)), 256, 1_000_000)
        if max_output >= max_input:
            raise PlatformError(t(lang, "err_output_gt_input"))
        max_parallel = integer("max_parallel_requests", 64, 1, 1024)
        api_key = str(form.get("api_key") or "").strip()

        with self._lock:
            rows = self._load()
            names = [r["model_name"] for r in rows]
            previous = None
            if original is None and name in names:
                raise PlatformError(t(lang, "err_alias_exists"), 409)
            if original is not None:
                if original not in names:
                    raise PlatformError(t(lang, "err_model_not_found"), 404)
                if name != original:
                    raise PlatformError(t(lang, "err_alias_immutable"))
                previous = rows[names.index(original)]

            prev_key_ref = str((previous or {}).get("litellm_params", {}).get("api_key") or "")
            prev_env = prev_key_ref.removeprefix("os.environ/") if prev_key_ref.startswith("os.environ/") else ""

            # Credential resolution (matches internal user_models.py ergonomics):
            # - If api_key is provided: store under explicit key_env, or existing non-anonymous env, or auto LIFEWORLD_USER_MODEL_<ALIAS>_KEY.
            # - If api_key is empty & key_env is explicit: reference os.environ/<key_env>.
            # - If api_key is empty & key_env is empty:
            #     * on edit, preserve existing env if valid (and not empty);
            #     * otherwise use ANONYMOUS_KEY (keyless internal vLLM/SGLang/Ollama).
            secret_to_write: tuple[str, str] | None = None
            ensure_anonymous = False
            if api_key:
                target_env = key_env or (prev_env if prev_env and prev_env != ANONYMOUS_KEY else _key_variable(name))
                secret_to_write = (target_env, api_key)
            elif key_env:
                target_env = key_env
            elif previous is not None and prev_env and prev_env != ANONYMOUS_KEY:
                target_env = prev_env
            else:
                target_env = ANONYMOUS_KEY
                ensure_anonymous = True

            params: dict = {"model": upstream}
            if api_base:
                params["api_base"] = api_base
            params["api_key"] = f"os.environ/{target_env}"
            params["max_parallel_requests"] = max_parallel
            if upstream.startswith("custom_openai/"):
                params["additional_drop_params"] = list(DEFAULT_DROP_PARAMS)
            if form.get("disable_thinking"):
                params["extra_body"] = {"thinking": {"type": "disabled"}}

            provider = upstream.split("/", 1)[0] if "/" in upstream else ""
            model_info: dict = {
                "max_input_tokens": max_input,
                "max_output_tokens": max_output,
                "supports_pdf_input": False,
                "harness_capabilities": {
                    "supports_vision": bool(form.get("supports_vision")),
                    "send_reasoning_content": bool(form.get("send_reasoning_content", True)),
                    "force_string_serializer": False,
                },
                "supported_endpoints": endpoints,
            }
            if provider in BYTE_LIMITED_PROVIDERS:
                prev_bytes = (previous or {}).get("model_info", {}).get("max_request_bytes")
                raw_bytes = form.get("max_request_bytes", prev_bytes)
                if raw_bytes is None:
                    model_info["max_request_bytes"] = DEFAULT_MAX_REQUEST_BYTES
                elif raw_bytes != "":
                    model_info["max_request_bytes"] = integer(
                        "max_request_bytes", DEFAULT_MAX_REQUEST_BYTES, 64 * 1024, 128 * 1024 * 1024
                    )
            if stops:
                model_info["provider_stop_sequences"] = stops

            if previous is not None:
                # Keep unrecognized LiteLLM settings an expert added by hand.
                for key, value in (previous.get("litellm_params") or {}).items():
                    if key not in {"model", "api_base", "api_key", "max_parallel_requests", "extra_body", "additional_drop_params"}:
                        params.setdefault(key, value)
                for key, value in (previous.get("model_info") or {}).items():
                    if key not in {
                        "max_input_tokens", "max_output_tokens", "supports_pdf_input",
                        "harness_capabilities", "supported_endpoints", "provider_stop_sequences",
                    }:
                        model_info.setdefault(key, value)

            row = {
                "model_name": name,
                "litellm_params": params,
                "model_info": model_info,
            }

            # Validate using the engine's exact validator before saving!
            try:
                from lifeworld.model_service.configuration import validate_models

                validate_models([row])
            except ImportError:
                pass
            except ValueError as error:
                raise PlatformError(str(error), 422) from error

            if previous is not None:
                rows[names.index(original)] = row
            else:
                rows.append(row)
            self._save(rows)
            if secret_to_write is not None:
                self._set_secret(secret_to_write[0], secret_to_write[1], lang=lang)
            if ensure_anonymous:
                self._ensure_anonymous_secret()
        return {"models": self.public()}

    def _probe(self, raw_model: str, api_base: str, api_key: str, *, disable_thinking: bool = False) -> dict:
        provider, _, model_id = raw_model.partition("/")
        if not model_id:
            return {"ok": False, "error": f"Invalid LiteLLM model '{raw_model}' — click Edit and Save to normalize."}
        if not api_base:
            defaults = {
                "openai": "https://api.openai.com/v1",
                "openrouter": "https://openrouter.ai/api/v1",
                "anthropic": "https://api.anthropic.com/v1",
            }
            api_base = defaults.get(provider, "")
        if not api_base:
            return {"ok": False, "error": f"No api_base configured for provider '{provider}'"}

        start = time.monotonic()
        if provider == "anthropic":
            url = api_base.rstrip("/") + "/messages"
            payload: dict = {"model": model_id, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply with OK."}]}
            headers = {
                "content-type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
        else:
            url = api_base.rstrip("/") + "/chat/completions"
            payload = {"model": model_id, "max_tokens": 16, "messages": [{"role": "user", "content": "Reply with OK."}]}
            if disable_thinking:
                payload["thinking"] = {"type": "disabled"}
            headers = {
                "content-type": "application/json",
                "authorization": f"Bearer {api_key}",
            }

        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read(8192)
                latency_ms = int((time.monotonic() - start) * 1000)
                return {"ok": True, "status": resp.status, "latency_ms": latency_ms, "url": url, "model": model_id}
        except urllib.error.HTTPError as err:
            latency_ms = int((time.monotonic() - start) * 1000)
            detail = err.read(1024).decode("utf-8", errors="replace").strip()
            return {"ok": False, "status": err.code, "latency_ms": latency_ms, "error": f"HTTP {err.code}: {detail[:260]}"}
        except Exception as err:  # noqa: BLE001
            latency_ms = int((time.monotonic() - start) * 1000)
            return {"ok": False, "latency_ms": latency_ms, "error": f"{type(err).__name__}: {err}"}

    def test_draft(self, form: dict, *, lang: str = "en") -> dict:
        if not isinstance(form, dict):
            raise PlatformError(t(lang, "err_invalid_config"))
        api_base = str(form.get("api_base") or "").strip().rstrip("/")
        if api_base and not re.fullmatch(r"https?://[^\s/$.?#][^\s]*", api_base):
            raise PlatformError(t(lang, "err_invalid_base"))
        raw_model = _normalize_upstream(str(form.get("upstream_model") or ""), api_base, lang=lang)
        key_env = str(form.get("key_env") or "").strip()
        if key_env and not ENV_NAME.fullmatch(key_env):
            raise PlatformError(t(lang, "err_invalid_key_env"))
        api_key = str(form.get("api_key") or "").strip()
        if not api_key:
            secrets = _env_lines(self.credentials)
            original = str(form.get("original") or "").strip()
            if key_env:
                api_key = secrets.get(key_env) or os.environ.get(key_env) or ""
                if not api_key:
                    return {"ok": False, "error": f"Environment variable {key_env} is not set in credentials.env"}
            elif original:
                row = next((r for r in self._load() if r.get("model_name") == original), None)
                key_ref = str(((row or {}).get("litellm_params") or {}).get("api_key") or "")
                env_name = key_ref.removeprefix("os.environ/") if key_ref.startswith("os.environ/") else ""
                if env_name == ANONYMOUS_KEY:
                    api_key = ANONYMOUS_VALUE
                elif env_name:
                    api_key = secrets.get(env_name) or os.environ.get(env_name) or ""
                    if not api_key:
                        return {"ok": False, "error": f"Environment variable {env_name} is not set in credentials.env"}
                else:
                    api_key = ANONYMOUS_VALUE
            else:
                api_key = ANONYMOUS_VALUE
        return self._probe(raw_model, api_base, api_key, disable_thinking=bool(form.get("disable_thinking")))

    def test_connection(self, name: str, *, lang: str = "en") -> dict:
        rows = self._load()
        row = next((r for r in rows if r.get("model_name") == name), None)
        if row is None:
            raise PlatformError(t(lang, "err_model_not_found"), 404)
        params = row.get("litellm_params") or {}
        raw_model = str(params.get("model") or "")
        api_base = str(params.get("api_base") or "").strip().rstrip("/")
        key_ref = str(params.get("api_key") or "")
        env_name = key_ref.removeprefix("os.environ/") if key_ref.startswith("os.environ/") else ""
        secrets = _env_lines(self.credentials)
        api_key = secrets.get(env_name) or os.environ.get(env_name) or ""
        if env_name == ANONYMOUS_KEY and not api_key:
            self._ensure_anonymous_secret()
            api_key = ANONYMOUS_VALUE
        if not env_name:
            return {"ok": False, "error": "Missing os.environ/ api_key reference — click Edit and Save to repair automatically."}
        if not api_key:
            return {"ok": False, "error": f"Environment variable {env_name} is not set in credentials.env"}
        extra = params.get("extra_body") or {}
        disable_thinking = isinstance(extra, dict) and isinstance(extra.get("thinking"), dict) and extra["thinking"].get("type") == "disabled"
        return self._probe(raw_model, api_base, api_key, disable_thinking=disable_thinking)

    def delete(self, name: str, *, lang: str = "en") -> dict:
        with self._lock:
            rows = self._load()
            kept = [r for r in rows if r["model_name"] != name]
            if len(kept) == len(rows):
                raise PlatformError(t(lang, "err_model_not_found"), 404)
            self._save(kept)
        return {"models": self.public()}

    def _ensure_anonymous_secret(self) -> None:
        existing = _env_lines(self.credentials)
        if existing.get(ANONYMOUS_KEY):
            return
        self._set_secret(ANONYMOUS_KEY, ANONYMOUS_VALUE)

    def _set_secret(self, name: str, value: str, *, lang: str = "en") -> None:
        if "\n" in value or "\r" in value:
            raise PlatformError(t(lang, "err_key_newline"))
        lines = self.credentials.read_text().splitlines() if self.credentials.is_file() else []
        kept = [l for l in lines if l.strip().removeprefix("export ").strip().partition("=")[0].strip() != name]
        kept.append(f"{name}={value}")
        self.credentials.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.credentials.with_name(f".{self.credentials.name}.tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(kept) + "\n")
        os.replace(self.credentials.with_name(f".{self.credentials.name}.tmp"), self.credentials)
        os.chmod(self.credentials, 0o600)
