"""Private subprocess entry point for CPU-heavy, finalized model evidence."""

from __future__ import annotations

import json
import asyncio
import math
from pathlib import Path
import sys

from harbor.environments.lifeworld.model_gateway import collect_model_evidence
from harbor.lifeworld_support.trial_evidence import trial_evidence_owner


def main() -> None:
    trial, output, timed_out, judge_states = sys.argv[1:]
    if timed_out not in {"0", "1"}:
        raise ValueError("invalid agent timeout flag")
    options = json.loads(judge_states)
    if not isinstance(options, dict) or set(options) != {
        "judge_gateway_states",
        "scoring_timeout_sec",
    }:
        raise ValueError("invalid evidence worker operation")
    judge_roots = options["judge_gateway_states"]
    if not isinstance(judge_roots, list) or not all(
        isinstance(path, str) and Path(path).is_absolute() for path in judge_roots
    ):
        raise ValueError("invalid explicit Judge evidence roots")
    # A controller can die before its child. The child, rather than the
    # controller's lifetime, owns exclusive export writes across recovery.
    with trial_evidence_owner(Path(output), exclusive=True):
        scoring_timeout = options["scoring_timeout_sec"]
        if scoring_timeout is None:
            result = collect_model_evidence(
                trial,
                Path(output),
                agent_timed_out=timed_out == "1",
                judge_gateway_states=tuple(Path(path) for path in judge_roots),
            )
        else:
            if (
                type(scoring_timeout) not in (float, int)
                or not math.isfinite(scoring_timeout)
                or scoring_timeout <= 0
                or judge_roots
            ):
                raise ValueError("invalid Judge worker deadline or source")
            from .judge_recovery import resume_scoring, _digest, _write

            source = Path(output).parent
            verifier = asyncio.run(
                resume_scoring(source, trial, timeout=scoring_timeout)
            )
            scored = {"trial": trial, "verifier": verifier}
            _write(source / "verifier/judge-result.json", scored)
            result = {"trial": trial, "score_digest": _digest(scored)}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
