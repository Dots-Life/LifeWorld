"""Controller-owned wall budgets for lightweight participant processes.

These files live beside model credentials on the trusted host, never in a Task
or agent filesystem. Deadlines are controller UTC, not simulated world time.
"""

import hashlib
import json
import math
from pathlib import Path
import time

from .dump import write_json


def budget_path(root, trial):
    key = hashlib.sha256(trial.encode()).hexdigest()
    return Path(root) / "participant-budgets" / (key + ".json")


def publish_budget(root, trial, *, phase, timeout_sec):
    if phase not in {
        "environment_setup",
        "agent_setup",
        "before_agent",
        "agent_execution",
    }:
        raise ValueError("invalid participant budget phase")
    if timeout_sec is not None and (
        type(timeout_sec) not in (int, float)
        or not math.isfinite(timeout_sec)
        or timeout_sec <= 0
    ):
        raise ValueError("invalid participant execution budget")
    now = time.time()
    write_json(
        budget_path(root, trial),
        {
            "trial": trial,
            "phase": phase,
            "source": "trial_controller_utc",
            "published_at": now,
            "deadline_at": None if timeout_sec is None else now + timeout_sec,
        },
    )


def read_budget(root, trial):
    path = budget_path(root, trial)
    if not path.exists():
        return None
    value = json.loads(path.read_text())
    deadline = value.get("deadline_at")
    if (
        value.get("trial") != trial
        or value.get("source") != "trial_controller_utc"
        or value.get("phase")
        not in {"environment_setup", "agent_setup", "before_agent", "agent_execution"}
        or (
            deadline is not None
            and (type(deadline) not in (int, float) or not math.isfinite(deadline))
        )
    ):
        raise ValueError("invalid controller participant budget receipt")
    return value
