#!/usr/bin/env python3
"""Run one Harbor trial, retrying transient Harbor-classified-retryable
infrastructure faults automatically.

Used by run_local_trial.sh inside the controller container; not meant to be
run standalone outside that environment (needs the Harbor venv's `harbor` on
PATH or passed explicitly).

    python3 retry_trial.py CONFIG_PATH HARBOR_BIN [--max-attempts N] [--backoff-sec N]

A trial's result.json carries a status (SCORED, UNSCORED, AGENT_FAILED,
ABANDONED, EXPIRED, or one of the *_FAULTED statuses) and a list of failures,
each with its own `retryable` flag written by Harbor itself. Only a *_FAULTED
status where every failure is retryable is worth retrying -- a real outcome
(scored or not) must never be silently replaced by a second attempt, and a
fault Harbor did not mark retryable will not be fixed by trying again.

Each retry gets its own artifact_subdir (Harbor's own attempts/attempt-NNN
convention) and trial_name, so it can never collide with a prior attempt's
run-plan.json or reuse its model-gateway identity.

Exits 0 once an attempt reaches any terminal result.json (scored or not,
retried or not) -- matching `harbor trials start`'s own exit-0-regardless-of-
outcome contract. Exits 1 only if no attempt ever produced a result.json at
all (a wrapper-level problem, not a trial outcome).
"""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
import time
from pathlib import Path

RETRY_STATUSES = {
    "WORLD_ENGINE_FAULTED",
    "EVALUATOR_FAULTED",
    "MODEL_SERVICE_FAULTED",
    "EVIDENCE_FAULTED",
}


def load_config(path: Path) -> dict:
    text = path.read_text()
    if path.suffix in (".yaml", ".yml"):
        import yaml

        return yaml.safe_load(text)
    return json.loads(text)


def trial_result_path(config: dict) -> Path:
    trials_dir = Path(config["trials_dir"])
    relative = config.get("artifact_subdir") or config["trial_name"]
    return trials_dir / relative / "result.json"


def attempt_config(base: dict, attempt: int) -> dict:
    if attempt == 1:
        return base
    config = copy.deepcopy(base)
    config["trial_name"] = f"{base['trial_name']}-attempt{attempt}"
    if base.get("artifact_subdir"):
        config["artifact_subdir"] = (
            f"{base['artifact_subdir']}/attempts/attempt-{attempt:03d}"
        )
    else:
        config.pop("artifact_subdir", None)
    return config


def classify(result_path: Path) -> tuple[bool, str]:
    """Return (should_retry, human-readable reason)."""
    if not result_path.is_file():
        return False, f"no result.json was written at {result_path}"
    result = json.loads(result_path.read_text())
    status = result.get("status")
    if status not in RETRY_STATUSES:
        return False, f"status {status} is a terminal outcome"
    failures = result.get("failures") or []
    if not failures:
        return False, f"status {status} has no failure detail to classify"
    non_retryable = [f.get("code", "?") for f in failures if not f.get("retryable")]
    if non_retryable:
        return False, f"status {status}, non-retryable failure(s): {', '.join(non_retryable)}"
    codes = ", ".join(f.get("code", "?") for f in failures)
    return True, f"status {status}, every failure retryable ({codes})"


def existing_max_attempt(base: dict) -> int:
    """Return the highest attempt number already present on disk for this trial (0 if none)."""
    trials_dir = Path(base["trials_dir"])
    relative = base.get("artifact_subdir") or base["trial_name"]
    root = trials_dir / relative
    max_att = 0
    if (root / "config.json").is_file() or (root / "result.json").is_file():
        max_att = 1
    attempts_dir = root / "attempts"
    if attempts_dir.is_dir():
        for child in attempts_dir.iterdir():
            if not child.is_dir() or not child.name.startswith("attempt-"):
                continue
            suffix = child.name.removeprefix("attempt-")
            if suffix.isdigit() and (
                (child / "config.json").is_file() or (child / "result.json").is_file()
            ):
                max_att = max(max_att, int(suffix))
    return max_att


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("harbor_bin", type=Path)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--backoff-sec", type=float, default=15)
    args = parser.parse_args()

    if args.max_attempts < 1:
        parser.error("--max-attempts must be at least 1")

    base_config = load_config(args.config)
    start_attempt = existing_max_attempt(base_config) + 1
    end_attempt = start_attempt + args.max_attempts - 1
    last_result_path: Path | None = None
    for step, attempt in enumerate(range(start_attempt, end_attempt + 1), 1):
        config = attempt_config(base_config, attempt)
        if attempt == 1:
            config_path = args.config
        else:
            config_path = args.config.with_name(
                f"{args.config.stem}-attempt{attempt}.json"
            )
            config_path.write_text(json.dumps(config, indent=2))
        print(
            f"=== attempt {attempt} (try {step}/{args.max_attempts}): trial_name="
            f"{config['trial_name']!r} artifact_subdir={config.get('artifact_subdir')!r}",
            file=sys.stderr,
        )
        subprocess.run(
            [str(args.harbor_bin), "trials", "start", "--config", str(config_path)]
        )
        last_result_path = trial_result_path(config)
        retry, reason = classify(last_result_path)
        print(f"=== attempt {attempt}: {reason}", file=sys.stderr)
        if not retry:
            return 0 if last_result_path.is_file() else 1
        if attempt < end_attempt:
            time.sleep(args.backoff_sec)
    print(
        f"=== giving up after {args.max_attempts} attempts (ended at attempt {end_attempt}), "
        "every attempt hit a retryable fault",
        file=sys.stderr,
    )
    return 0 if last_result_path is not None and last_result_path.is_file() else 1


if __name__ == "__main__":
    raise SystemExit(main())
