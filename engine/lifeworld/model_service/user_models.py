"""Self-service model registration and editing for platform users (admin/staff).

A user describes an OpenAI-compatible upstream through a small form. This
module turns it into a standard model definition, stores an optional API key
privately, and registers it through the same isolated preflight and versioned
registry as operator registrations -- no platform restart. Any formal user may
edit any model; each edit is a new preflighted version with recorded history
(actor, time, changed fields -- never key values).

Credential rules (never weaker than the operator path):
* Keys are stored in a separate private file (LIFEWORLD_USER_MODEL_CREDENTIAL_ENV,
  mode 0600) under a per-alias variable LIFEWORLD_USER_MODEL_<ALIAS>_KEY.
* A user model may reference only its own key variable, or the anonymous
  placeholder for upstreams that need no key. It can never reference an
  existing operator secret.
* Keys are never returned by any API; views report only whether one is set.
* Editing without a new key keeps the existing credential reference, including
  an operator secret, which is used by the gateway but never read or exposed
  here. Editing with a new key rotates the alias's own user key variable.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from pathlib import Path

from .configuration import ENDPOINT_PROTOCOLS, validate_models

ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}")
UPSTREAM_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}")
ANONYMOUS_KEY = "LIFEWORLD_USER_MODEL_ANONYMOUS_KEY"
ANONYMOUS_VALUE = "anonymous"
MAX_CONTEXT = 4 * 1024 * 1024
DEFAULT_MAX_REQUEST_BYTES = 16 * 1024 * 1024
MIN_REQUEST_BYTES = 64 * 1024
MAX_REQUEST_BYTES = 128 * 1024 * 1024
DEFAULT_ENDPOINTS = ("/v1/messages", "/v1/chat/completions", "/v1/responses")


def key_variable(alias: str) -> str:
    return "LIFEWORLD_USER_MODEL_" + re.sub(r"[^A-Z0-9]", "_", alias.upper()) + "_KEY"


def build_definition(form: dict) -> dict:
    """Validate a user form and produce exactly one model definition."""
    alias = form.get("alias")
    if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
        raise ValueError("模型名称须为 2～63 位字母、数字、点、下划线或连字符，并以字母或数字开头")
    base = form.get("api_base")
    if not isinstance(base, str) or not re.fullmatch(r"https?://[^\s/$.?#][^\s]*", base):
        raise ValueError("端点须为 http(s):// 开头的地址，例如 http://10.0.0.1:18000/v1")
    upstream = form.get("upstream_model")
    if not isinstance(upstream, str) or not UPSTREAM_MODEL.fullmatch(upstream):
        raise ValueError("上游模型名不合法")
    context = form.get("max_input_tokens")
    output = form.get("max_output_tokens", 131072)
    for value, label in ((context, "上下文长度"), (output, "最大输出长度")):
        if type(value) is not int or not 1024 <= value <= MAX_CONTEXT:
            raise ValueError(f"{label}须为 1024～{MAX_CONTEXT} 的整数")
    if output > context:
        raise ValueError("最大输出长度不能超过上下文长度")
    endpoints = form.get("supported_endpoints") or list(DEFAULT_ENDPOINTS)
    if not isinstance(endpoints, list) or not endpoints or any(e not in ENDPOINT_PROTOCOLS for e in endpoints):
        raise ValueError("支持的协议须从 messages / chat/completions / responses 中选择")
    vision = form.get("supports_vision", False)
    reasoning = form.get("send_reasoning_content", True)
    if type(vision) is not bool or type(reasoning) is not bool:
        raise ValueError("能力开关须为布尔值")
    concurrency = form.get("max_parallel_requests", 64)
    if type(concurrency) is not int or not 1 <= concurrency <= 512:
        raise ValueError("最大并发须为 1～512 的整数")
    max_request_bytes = form.get("max_request_bytes", DEFAULT_MAX_REQUEST_BYTES)
    if max_request_bytes is not None and (
        type(max_request_bytes) is not int
        or not MIN_REQUEST_BYTES <= max_request_bytes <= MAX_REQUEST_BYTES
    ):
        raise ValueError(
            f"单次请求体字节上限须为 {MIN_REQUEST_BYTES}～{MAX_REQUEST_BYTES} 的整数或留空"
        )
    has_key = bool(form.get("api_key"))
    model_info = {
        "max_input_tokens": context,
        "max_output_tokens": output,
        "supports_pdf_input": False,
        "harness_capabilities": {
            "supports_vision": vision,
            "send_reasoning_content": reasoning,
            "force_string_serializer": False,
        },
        "supported_endpoints": list(endpoints),
    }
    if max_request_bytes is not None:
        model_info["max_request_bytes"] = max_request_bytes
    model = {
        "model_name": alias,
        "litellm_params": {
            "model": "custom_openai/" + upstream,
            "api_base": base.rstrip("/"),
            "api_key": "os.environ/" + (key_variable(alias) if has_key else ANONYMOUS_KEY),
            "max_parallel_requests": concurrency,
            "additional_drop_params": ["reasoning_effort", "client_metadata"],
        },
        "model_info": model_info,
    }
    validate_models([model])
    return model


def credential_owned_by(model: dict) -> bool:
    """A user model may reference only its own key or the anonymous key."""
    reference = model["litellm_params"]["api_key"].removeprefix("os.environ/")
    return reference in {key_variable(model["model_name"]), ANONYMOUS_KEY}


def store_key(path: Path, alias: str, key: str | None, *, replace: bool = False) -> None:
    """Write the alias key (or ensure the anonymous key) into the private file.

    ``replace`` rotates an existing alias key (model edit); registration never
    replaces one so a reused alias cannot capture another user's key.
    """
    if key is not None and (not isinstance(key, str) or not key.strip() or "\n" in key or len(key) > 4096):
        raise ValueError("API Key 不合法")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.with_name(path.name + ".lock")
    with open(lock, "a") as owner:
        os.chmod(lock, 0o600)
        fcntl.flock(owner, fcntl.LOCK_EX)
        lines = path.read_text().splitlines() if path.exists() else []
        values = dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("#"))
        values.setdefault(ANONYMOUS_KEY, ANONYMOUS_VALUE)
        if key is not None:
            name = key_variable(alias)
            if not replace and name in values and values[name] != json.dumps(key.strip()):
                raise ValueError("该模型名称已登记过 API Key；模型名称不可复用")
            values[name] = json.dumps(key.strip())
        fd, temporary = tempfile.mkstemp(prefix=".user-models-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as target:
                target.write("".join(f"{k}={v}\n" for k, v in sorted(values.items())))
                target.flush()
                os.fsync(target.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def public_view(row: dict, availability: dict | None, version: dict | None = None) -> dict:
    """What any platform user may see: never a credential value."""
    params, info = row["litellm_params"], row["model_info"]
    reference = params["api_key"].removeprefix("os.environ/")
    version = version or {"version": 1, "registered_by": None, "updated_by": None, "history": []}
    return {
        "name": row["model_name"],
        "upstream_model": params["model"].split("/", 1)[1] if "/" in params["model"] else params["model"],
        "provider": params["model"].split("/", 1)[0],
        "api_base": params.get("api_base"),
        "max_input_tokens": info.get("max_input_tokens"),
        "max_output_tokens": info.get("max_output_tokens"),
        "max_request_bytes": info.get("max_request_bytes"),
        "max_parallel_requests": params.get("max_parallel_requests"),
        "provider_stop_sequences": list(info.get("provider_stop_sequences") or []),
        "supports_vision": (info.get("harness_capabilities") or {}).get("supports_vision"),
        "send_reasoning_content": (info.get("harness_capabilities") or {}).get(
            "send_reasoning_content", True
        ),
        "supported_endpoints": list(info.get("supported_endpoints", [])),
        "editable": params["model"].startswith("custom_openai/"),
        "version": version["version"],
        "registered_by": version["registered_by"],
        "updated_by": version["updated_by"],
        "history": [
            {k: entry[k] for k in ("version", "actor", "at", "changed_fields")}
            for entry in version["history"]
        ],
        "protocols": [ENDPOINT_PROTOCOLS[e] for e in info.get("supported_endpoints", [])],
        "credential": "anonymous" if reference == ANONYMOUS_KEY else "configured",
        "user_registered": reference.startswith("LIFEWORLD_USER_MODEL_"),
        "availability": {
            "protocols": (availability or {}).get("protocols", []),
            "unavailable_reason": (availability or {}).get("unavailable_reason"),
        },
    }


def register_user_model(form: dict, *, registry_root: Path, operator_credentials: Path,
                        user_credentials: Path, workers: int, actor: str | None = None) -> dict:
    """Validate, preflight with the user's own key, and publish atomically."""
    from uuid import uuid4

    from .configuration import model_digest
    from .dump import write_json
    from .register import preflight
    from .registry import append_registry, read_registry
    from .supervisor import validate_workers

    model = build_definition(form)
    if not credential_owned_by(model):
        raise ValueError("用户模型只能使用自己上传的 API Key")
    current = read_registry(registry_root)
    if any(row["model_name"] == model["model_name"] for row in current["models"]):
        raise ValueError("模型名称已存在；已登记的模型不可修改，请换一个名称")
    validate_workers([model], workers)
    key = form.get("api_key") or None
    # Preflight sees exactly this model's credential, never the operator file.
    with tempfile.TemporaryDirectory(prefix="lifeworld-user-model-") as temporary:
        probe = Path(temporary) / "credentials.env"
        reference = model["litellm_params"]["api_key"].removeprefix("os.environ/")
        probe.write_text(f"{reference}={json.dumps(key.strip() if key else ANONYMOUS_VALUE)}\n")
        os.chmod(probe, 0o600)
        evidence = Path(registry_root) / "checks" / (model["model_name"] + "-" + uuid4().hex)
        checked = preflight(model, probe, evidence)
    store_key(user_credentials, model["model_name"], key)
    published = append_registry(
        registry_root, model, checked, expected_revision=current["revision"], actor=actor
    )
    receipt = {
        "model": model["model_name"],
        "revision": published["revision"],
        "version": 1,
        "digest": model_digest(model),
        "protocols": checked["protocols"],
        "platform_restarted": False,
    }
    write_json(evidence / "registration.json", receipt)
    return receipt


EDITABLE_FIELDS = (
    "api_base", "upstream_model", "max_input_tokens", "max_output_tokens",
    "max_request_bytes",
    "supported_endpoints", "supports_vision", "send_reasoning_content",
    "max_parallel_requests", "provider_stop_sequences",
)


def form_from_model(row: dict) -> dict:
    """The editable form of an existing definition (no credential)."""
    params, info = row["litellm_params"], row["model_info"]
    provider, _, upstream = params["model"].partition("/")
    if provider != "custom_openai":
        raise ValueError("该模型由平台维护人以配置文件登记，暂不支持在页面编辑")
    capabilities = info.get("harness_capabilities") or {}
    return {
        "alias": row["model_name"],
        "api_base": params.get("api_base"),
        "upstream_model": upstream,
        "max_input_tokens": info.get("max_input_tokens"),
        "max_output_tokens": info.get("max_output_tokens", 131072),
        "max_request_bytes": info.get("max_request_bytes"),
        "supported_endpoints": list(info.get("supported_endpoints", [])),
        "supports_vision": capabilities.get("supports_vision", False),
        "send_reasoning_content": capabilities.get("send_reasoning_content", True),
        "max_parallel_requests": params.get("max_parallel_requests", 64),
        "provider_stop_sequences": list(info.get("provider_stop_sequences") or []),
    }


def _edited_definition(existing: dict, form: dict, *, rotate: bool) -> dict:
    """Apply editable fields; keep everything else of the existing definition."""
    merged = {**form_from_model(existing), **{k: form[k] for k in EDITABLE_FIELDS if k in form}}
    if rotate:
        merged["api_key"] = "rotated"  # placeholder: selects the alias key variable
    built = build_definition(merged)
    model = json.loads(json.dumps(existing))
    model["litellm_params"].update(
        {k: built["litellm_params"][k] for k in ("model", "api_base", "max_parallel_requests")}
    )
    model["model_info"].update(
        {k: built["model_info"][k] for k in ("max_input_tokens", "max_output_tokens", "supported_endpoints")}
    )
    if "max_request_bytes" in built["model_info"]:
        model["model_info"]["max_request_bytes"] = built["model_info"]["max_request_bytes"]
    else:
        model["model_info"].pop("max_request_bytes", None)
    capabilities = dict(model["model_info"].get("harness_capabilities") or {
        "supports_vision": False, "send_reasoning_content": True, "force_string_serializer": False})
    capabilities["supports_vision"] = built["model_info"]["harness_capabilities"]["supports_vision"]
    capabilities["send_reasoning_content"] = built["model_info"]["harness_capabilities"]["send_reasoning_content"]
    if capabilities["supports_vision"]:
        capabilities["force_string_serializer"] = False
    model["model_info"]["harness_capabilities"] = capabilities
    # v3.6 I-3: stop sequences the gateway adds for this upstream (e.g. a
    # served model that leaks its end token as text). Empty list removes it.
    stops = merged.get("provider_stop_sequences") or []
    if stops:
        model["model_info"]["provider_stop_sequences"] = list(stops)
    else:
        model["model_info"].pop("provider_stop_sequences", None)
    if rotate:
        model["litellm_params"]["api_key"] = built["litellm_params"]["api_key"]
    validate_models([model])
    return model


def _changed_fields(before: dict, after: dict, rotated: bool) -> list[str]:
    old, new = form_from_model(before), form_from_model(after)
    fields = [k for k in EDITABLE_FIELDS if old.get(k) != new.get(k)]
    if rotated:
        fields.append("api_key")
    return fields


def update_user_model(form: dict, *, registry_root: Path, operator_credentials: Path,
                      user_credentials: Path, workers: int, actor: str | None) -> dict:
    """Preflight an edited definition and publish it as a new version.

    Any formal user may edit any model. A blank key keeps the current
    credential reference (an operator secret stays referenced, never read
    here); a new key rotates this alias's own user key variable.
    """
    from uuid import uuid4

    from .configuration import model_digest
    from .dump import write_json
    from .register import credential_environment, preflight
    from .registry import model_version, read_registry, replace_registry
    from .supervisor import validate_workers

    alias = form.get("alias")
    expected = form.get("expected_version")
    if type(expected) is not int:
        raise ValueError("编辑须提供当前版本号（expected_version）")
    current = read_registry(registry_root)
    existing = next((row for row in current["models"] if row["model_name"] == alias), None)
    if existing is None:
        raise ValueError("模型不存在")
    if model_version(current, alias) != expected:
        raise ValueError(f"模型已被他人修改（当前版本 v{model_version(current, alias)}），请刷新后重试")
    key = form.get("api_key") or None
    model = _edited_definition(existing, form, rotate=key is not None)
    changed = _changed_fields(existing, model, key is not None)
    if not changed:
        return {"model": alias, "revision": current["revision"], "version": expected,
                "digest": model_digest(existing), "protocols": current["availability"][alias]["protocols"],
                "unchanged": True, "platform_restarted": False}
    validate_workers([model], workers)
    reference = model["litellm_params"]["api_key"].removeprefix("os.environ/")
    with tempfile.TemporaryDirectory(prefix="lifeworld-user-model-") as temporary:
        probe = Path(temporary) / "credentials.env"
        if key is not None:
            value = key.strip()
        elif reference == ANONYMOUS_KEY:
            value = ANONYMOUS_VALUE
        else:
            # Keep the existing secret: resolve it only into the private probe
            # file for the isolated preflight; never returned or logged.
            source = Path(user_credentials if reference.startswith("LIFEWORLD_USER_MODEL_")
                          else operator_credentials)
            try:
                value = credential_environment(existing, source).get(reference)
            except (OSError, ValueError):
                value = None
            if not value:
                raise ValueError("现有模型凭据不可用，请填写新的 API Key")
        probe.write_text(f"{reference}={json.dumps(value)}\n")
        os.chmod(probe, 0o600)
        evidence = Path(registry_root) / "checks" / (alias + "-v" + str(expected + 1) + "-" + uuid4().hex)
        checked = preflight(model, probe, evidence)
    if key is not None:
        store_key(user_credentials, alias, key, replace=True)
    published = replace_registry(
        registry_root, model, checked, expected_version=expected, actor=actor,
        changed_fields=changed, expected_revision=current["revision"],
    )
    receipt = {
        "model": alias,
        "revision": published["revision"],
        "version": model_version(published, alias),
        "digest": model_digest(model),
        "protocols": checked["protocols"],
        "changed_fields": changed,
        "platform_restarted": False,
    }
    write_json(evidence / "registration.json", receipt)
    return receipt


def main():
    """Subprocess entry: JSON form on stdin, JSON receipt or error on stdout."""
    import sys

    try:
        form = json.loads(sys.stdin.read())
        operation = form.pop("_operation", "register")
        actor = form.pop("_actor", None)
        handler = {"register": register_user_model, "update": update_user_model}[operation]
        receipt = handler(
            form,
            registry_root=Path(os.environ["LIFEWORLD_MODEL_REGISTRY_ROOT"]),
            operator_credentials=Path(os.environ["LIFEWORLD_MODEL_CREDENTIAL_ENV"]),
            user_credentials=Path(os.environ["LIFEWORLD_USER_MODEL_CREDENTIAL_ENV"]),
            workers=int(os.environ.get("LIFEWORLD_MODEL_PROXY_WORKERS", "1")),
            actor=actor if isinstance(actor, str) else None,
        )
        print(json.dumps({"ok": True, **receipt}, ensure_ascii=False))
    except Exception as error:  # report a safe message; never echo the key
        message = str(error)
        secret = (form.get("api_key") if isinstance(locals().get("form"), dict) else None) or ""
        if isinstance(secret, str) and len(secret.strip()) >= 4:
            message = message.replace(secret.strip(), "***")
        print(json.dumps({"ok": False, "error": message[:500]}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
