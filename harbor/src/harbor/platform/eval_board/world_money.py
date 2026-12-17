"""Aggregate simulated in-world money (never model spend) for the board.

Each trial carries ``world_money_detail`` from ``world-money.json`` of its
latest attempt. Only complete documents enter sums and means; a complete
document without any movement is a true zero in every currency. Currencies
are never added together. Superseded retry attempts are not counted: their
worlds are discarded, so only the latest attempt's world money is meaningful.
"""

from __future__ import annotations

from collections import defaultdict
import math
from statistics import fmean


def _detail(trial):
    detail = trial.get("world_money_detail")
    if isinstance(detail, dict) and type(detail.get("complete")) is bool:
        amounts = detail.get("amounts")
        if not isinstance(amounts, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("currency"), str)
            or not item["currency"]
            or type(item.get("net")) not in {int, float}
            or not math.isfinite(item["net"])
            or any(
                type(item[key]) not in {int, float} or not math.isfinite(item[key])
                for key in ("spent", "refunded", "pending", "cart")
                if key in item
            )
            for item in amounts
        ):
            return None
        if len({item["currency"] for item in amounts}) != len(amounts):
            return None
        return detail
    # Legacy/minimal rows: a single {amount, currency} net value.
    money = trial.get("world_money")
    if (
        isinstance(money, dict)
        and isinstance(money.get("currency"), str)
        and money["currency"]
        and isinstance(money.get("amount"), (int, float))
        and not isinstance(money.get("amount"), bool)
        and math.isfinite(money["amount"])
    ):
        return {
            "complete": True,
            "amounts": [{"currency": money["currency"], "net": money["amount"]}],
        }
    return None


def _nets(detail):
    return {
        item["currency"]: item["net"]
        for item in detail.get("amounts") or []
        if isinstance(item, dict) and isinstance(item.get("currency"), str)
    }


def total(trials) -> dict:
    """Sum net/spent/refunded/pending per currency over complete trials."""
    sums = defaultdict(lambda: defaultdict(float))
    complete = incomplete = missing = 0
    for trial in trials:
        detail = _detail(trial)
        if detail is None:
            missing += 1
            continue
        if not detail["complete"]:
            incomplete += 1
            continue
        complete += 1
        for item in detail.get("amounts") or []:
            for key in ("net", "spent", "refunded", "pending", "cart"):
                value = item.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    sums[item["currency"]][key] += value
    return {
        "amounts": [
            {
                "currency": currency,
                **{key: round(value, 2) for key, value in row.items()},
            }
            for currency, row in sorted(sums.items())
        ],
        "complete_trials": complete,
        "incomplete_trials": incomplete,
        "missing_trials": missing,
    }


def mean(trials) -> dict:
    """Per-currency mean net spend over complete trials (zero if none moved)."""
    rows = [_detail(trial) for trial in trials]
    complete = [_nets(row) for row in rows if row is not None and row["complete"]]
    currencies = sorted({code for nets in complete for code in nets})
    return {
        "amounts": [
            {
                "currency": code,
                "amount": round(fmean(nets.get(code, 0) for nets in complete), 2),
            }
            for code in currencies
        ],
        "complete_trials": len(complete),
        "incomplete_trials": sum(
            1 for row in rows if row is not None and not row["complete"]
        ),
        "missing_trials": sum(1 for row in rows if row is None),
    }


def single(summary: dict):
    """Legacy ``{amount, currency}`` view: only for exactly one currency."""
    amounts = summary["amounts"]
    if len(amounts) != 1 or not summary["complete_trials"]:
        return None
    return {"amount": amounts[0]["amount"], "currency": amounts[0]["currency"]}
