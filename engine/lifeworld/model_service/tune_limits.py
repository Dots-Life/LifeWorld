"""Hot-adjust model concurrency and shared Admission TPM/RPM quotas with digest refresh.

Publishes a new monotonic version of an existing model alias via ``replace_registry``
so ``availability[model].digest`` stays cryptographically aligned and live
``admission.py`` instances pick up the updated limits on their next refresh cycle.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
from typing import Any

from .configuration import model_digest
from .registry import model_version, read_registry, replace_registry


def tune_model_limits(
    registry_root: Path,
    model_name: str,
    *,
    max_parallel_requests: int | None = None,
    tpm: int | None = None,
    rpm: int | None = None,
    quota_key: str | None = None,
    clear_quotas: bool = False,
    actor: str = "operator:tune_limits",
) -> dict[str, Any]:
    """Update concurrency/TPM/RPM settings for ``model_name`` and refresh its digest."""
    if (
        max_parallel_requests is None
        and tpm is None
        and rpm is None
        and quota_key is None
        and not clear_quotas
    ):
        raise ValueError("at least one limit field must be specified")

    current = read_registry(registry_root)
    existing = next(
        (row for row in current["models"] if row["model_name"] == model_name), None
    )
    if existing is None:
        raise ValueError(f"model alias {model_name!r} is not registered")

    updated = deepcopy(existing)
    changed_fields: list[str] = []

    if max_parallel_requests is not None:
        if type(max_parallel_requests) is not int or max_parallel_requests < 1:
            raise ValueError("max_parallel_requests must be a positive integer")
        updated["litellm_params"]["max_parallel_requests"] = max_parallel_requests
        changed_fields.append("litellm_params.max_parallel_requests")

    info = updated.setdefault("model_info", {})
    if clear_quotas:
        if "admission_quotas" in info:
            del info["admission_quotas"]
            changed_fields.append("model_info.admission_quotas")
    elif tpm is not None or rpm is not None or quota_key is not None:
        quotas = dict(info.get("admission_quotas") or {})
        if tpm is not None:
            if type(tpm) is not int or tpm < 1:
                raise ValueError("tpm must be a positive integer")
            quotas["tpm"] = tpm
            changed_fields.append("model_info.admission_quotas.tpm")
        if rpm is not None:
            if type(rpm) is not int or rpm < 1:
                raise ValueError("rpm must be a positive integer")
            quotas["rpm"] = rpm
            changed_fields.append("model_info.admission_quotas.rpm")
        if quota_key is not None:
            if not isinstance(quota_key, str) or not quota_key.strip():
                raise ValueError("quota_key must be a non-empty string")
            quotas["quota_key"] = quota_key.strip()
            changed_fields.append("model_info.admission_quotas.quota_key")
        info["admission_quotas"] = quotas

    availability = deepcopy(current["availability"][model_name])
    availability["digest"] = model_digest(updated)

    published = replace_registry(
        registry_root,
        updated,
        availability,
        expected_version=model_version(current, model_name),
        expected_revision=current["revision"],
        actor=actor,
        changed_fields=changed_fields,
    )
    return {
        "model_name": model_name,
        "revision": published["revision"],
        "version": model_version(published, model_name),
        "digest": availability["digest"],
        "max_parallel_requests": updated["litellm_params"]["max_parallel_requests"],
        "admission_quotas": updated.get("model_info", {}).get("admission_quotas"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-parallel", type=int, default=None)
    parser.add_argument("--tpm", type=int, default=None)
    parser.add_argument("--rpm", type=int, default=None)
    parser.add_argument("--quota-key", type=str, default=None)
    parser.add_argument("--clear-quotas", action="store_true")
    parser.add_argument("--actor", default="operator:tune_limits")
    args = parser.parse_args(argv)
    result = tune_model_limits(
        args.registry,
        args.model,
        max_parallel_requests=args.max_parallel,
        tpm=args.tpm,
        rpm=args.rpm,
        quota_key=args.quota_key,
        clear_quotas=args.clear_quotas,
        actor=args.actor,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
