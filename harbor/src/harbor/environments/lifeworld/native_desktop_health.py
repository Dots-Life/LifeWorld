"""Read only controller-published fatal CUA receipts, never optional recording."""

import json

from harbor.agents.lifeworld.desktop_health import read_receipt
from harbor.models.trial.outcome import EvidenceFaultError, WorldEngineFaultError


def require_desktop_runtime(root):
    try:
        receipt = read_receipt(root)
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise EvidenceFaultError(
            "Desktop health receipt is invalid", code="desktop_health_invalid"
        ) from error
    if receipt is not None:
        raise WorldEngineFaultError(
            "Installed desktop tool failed irrecoverably: "
            + json.dumps(receipt, ensure_ascii=False),
            code=receipt["failure"]["code"],
            phase="agent_execution",
            retryable=False,
        )
