"""Pure API cost accounting for the evaluated agent's model usage.

Only the agent is priced: Actor (NPC / user simulator) and Judge calls are
platform overhead and are not part of a Trial's cost. Usage comes from the
agent fields of the gateway ledger (``model-usage.json``); prices come from a
versioned table (``LIFEWORLD_MODEL_PRICES``). A model without a configured price
remains unpriced. Unknown usage and prices are never zero: the result is
marked incomplete and known priced amounts are reported as lower bounds.
"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
import json
import math
import os
from pathlib import Path
from typing import Any, TypeGuard, cast

PRICE_SCHEMA = "lifeworld.model-prices"
PRICES_ENV = "LIFEWORLD_MODEL_PRICES"
TOKEN_FIELDS = (
    "input_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "output_tokens",
)
_PRICE_FIELDS = {
    "input_tokens": "input",
    "cache_read_tokens": "cache_read",
    "cache_creation_tokens": "cache_creation",
    "output_tokens": "output",
}
_PER_TOKENS = 1_000_000
_MAX_COUNTER = 2**53 - 1
ROLES = ("agent",)
DEFAULT_CURRENCY = "CNY"


class PriceTableError(ValueError):
    pass


def _price(value):
    try:
        return value is None or (
            type(value) in {int, float} and math.isfinite(value) and value >= 0
        )
    except OverflowError:
        return False


def _moment(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise PriceTableError("effective_from must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise PriceTableError("effective_from must be an ISO timestamp") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_price_table(document: object) -> dict[str, list[dict]]:
    """Validate a price document; return alias -> versions (oldest first).

    Missing prices remain unknown. A currency default applies only when
    explicitly supplied in the price document; explicit zero rates are valid.
    """
    if not isinstance(document, dict):
        raise PriceTableError("price table schema_id is invalid")
    document = cast(dict[str, Any], document)
    if document.get("schema_id") != PRICE_SCHEMA:
        raise PriceTableError("price table schema_id is invalid")
    default_currency = document.get("default_currency")
    if default_currency is not None and (
        not isinstance(default_currency, str) or not default_currency.strip()
    ):
        raise PriceTableError("default_currency is invalid")
    models = document.get("models")
    if not isinstance(models, dict):
        raise PriceTableError("price table models must be an object")
    table = {}
    for alias, entry in models.items():
        versions = entry if isinstance(entry, list) else [entry]
        parsed = []
        for version in versions:
            if not isinstance(version, dict):
                raise PriceTableError(f"price entry for {alias} is invalid")
            currency = version.get("currency")
            if currency is not None and (
                not isinstance(currency, str) or not currency.strip()
            ):
                raise PriceTableError(f"currency for {alias} is invalid")
            prices = {key: version.get(key) for key in _PRICE_FIELDS.values()}
            if not all(_price(value) for value in prices.values()):
                raise PriceTableError(f"prices for {alias} must be >= 0 or null")
            parsed.append(
                {
                    "currency": currency or default_currency,
                    **prices,
                    "effective_from": _moment(version.get("effective_from")),
                }
            )
        parsed.sort(
            key=lambda item: item["effective_from"] or datetime.min.replace(tzinfo=UTC)
        )
        table[alias] = parsed
    return table


def price_table_path() -> Path | None:
    configured = os.environ.get(PRICES_ENV)
    if configured:
        return Path(configured)
    engine = os.environ.get("WORLD_ENGINE_ROOT")
    if engine:
        return Path(engine) / "configs" / "pricing" / "model_prices.json"
    models = os.environ.get("LIFEWORLD_MODEL_CONFIG_DIRECTORY")
    if models:
        return Path(models).parent / "pricing" / "model_prices.json"
    return None


@lru_cache(maxsize=8)
def _load(path: str, signature: tuple) -> dict[str, list[dict]]:
    del signature
    with open(path, "rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise PriceTableError("price table is too large")
    return parse_price_table(json.loads(raw))


def load_prices(path: Path | None = None) -> tuple[dict[str, list[dict]], str | None]:
    """Return (table, warning). A missing/invalid table prices nothing."""
    path = path or price_table_path()
    if path is None:
        return {}, "未配置模型单价表"
    try:
        info = path.stat()
        return _load(
            str(path), (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        ), None
    except FileNotFoundError:
        return {}, "模型单价表不存在"
    except (OSError, ValueError, UnicodeError):
        return {}, "模型单价表无法读取或格式无效"


def select_price(table, model, at: datetime | None = None) -> dict | None:
    versions = table.get(model) or []
    if at is None and any(
        version["effective_from"] is not None for version in versions
    ):
        return None
    chosen = None
    for version in versions:
        start = version["effective_from"]
        if start is None or (at is not None and start <= at):
            chosen = version
    return chosen


def ledger_lines(ledger: dict, fallback_model: str | None):
    """Return the agent line priced for this attempt (agent-only ledger fields)."""
    if not isinstance(fallback_model, str) or not fallback_model:
        return None
    return [{**ledger, "principal": "agent", "model": fallback_model}]


def role(principal: str) -> str:
    return "actor" if principal.startswith("actor:") else principal


def _empty():
    return {
        "amounts": {},
        "complete": True,
        "unpriced_models": set(),
        "usage_incomplete": False,
        "missing_ledgers": 0,
        "legacy_ledgers": 0,
        "attempts": 0,
        "by_role": {},
    }


def _add(target, currency, amount):
    target[currency] = target.get(currency, 0.0) + amount


def _role_part(state, name):
    return state["by_role"].setdefault(name, {"amounts": {}, "complete": True})


def _line(state, line, table, at):
    name = role(line["principal"])
    part = _role_part(state, name)
    if "requests" not in line:
        state["usage_incomplete"] = True
        state["complete"] = part["complete"] = False
    if line.get("requests") == 0:
        price = select_price(table, line["model"], at)
        if price and price.get("currency"):
            _add(state["amounts"], price["currency"], 0)
            _add(part["amounts"], price["currency"], 0)
        return
    tokens = {field: line.get(field) for field in TOKEN_FIELDS}
    if any(value is None for value in tokens.values()):
        state["usage_incomplete"] = True
        state["complete"] = part["complete"] = False
        return
    if line.get("usage_complete") is not True:
        state["usage_incomplete"] = True
        state["complete"] = part["complete"] = False
    price = select_price(table, line["model"], at)
    needed = [field for field, value in tokens.items() if value > 0]
    if not needed:
        if price and price.get("currency"):
            _add(state["amounts"], price["currency"], 0)
            _add(part["amounts"], price["currency"], 0)
        return
    if price is None or not price.get("currency"):
        state["unpriced_models"].add(line["model"])
        state["complete"] = part["complete"] = False
        return
    priced = [field for field in needed if price.get(_PRICE_FIELDS[field]) is not None]
    if len(priced) != len(needed):
        state["unpriced_models"].add(line["model"])
        state["complete"] = part["complete"] = False
    if not priced:
        return
    amount = sum(tokens[field] * price[_PRICE_FIELDS[field]] for field in priced)
    amount /= _PER_TOKENS
    if not math.isfinite(amount):
        state["unpriced_models"].add(line["model"])
        state["complete"] = part["complete"] = False
        return
    _add(state["amounts"], price["currency"], amount)
    _add(part["amounts"], price["currency"], amount)


def _amounts(values):
    return [
        {"currency": currency, "amount": values[currency]}
        for currency in sorted(values)
    ]


def _finish(state) -> dict:
    complete = state["complete"]
    if complete:
        status = "complete"
    elif state["amounts"]:
        status = "partial"
    elif state["unpriced_models"]:
        status = "unpriced"
    else:
        status = "unavailable"
    return {
        "status": status,
        "complete": complete,
        # Partial values are lower bounds of known, priced usage.
        "amounts": _amounts(state["amounts"]),
        "by_role": {
            name: {
                "complete": part["complete"],
                "amounts": _amounts(part["amounts"]),
            }
            for name, part in sorted(
                state["by_role"].items(),
                key=lambda item: (
                    ROLES.index(item[0]) if item[0] in ROLES else len(ROLES),
                    item[0],
                ),
            )
        },
        "unpriced_models": sorted(state["unpriced_models"]),
        "usage_incomplete": state["usage_incomplete"],
        "missing_ledgers": state["missing_ledgers"],
        "legacy_ledgers": state["legacy_ledgers"],
        "attempts": state["attempts"],
    }


def trial_cost(
    ledger: dict | None,
    table: dict,
    *,
    fallback_model: str | None = None,
    at: datetime | None = None,
) -> dict:
    """Price one attempt. ``ledger`` must already be validated by its reader."""
    state = _empty()
    state["attempts"] = 1
    if ledger is None:
        state["missing_ledgers"] = 1
        state["complete"] = False
        return _finish(state)
    lines = ledger_lines(ledger, fallback_model)
    if lines is None:
        state["missing_ledgers"] = 1
        state["complete"] = False
        return _finish(state)
    for line in lines:
        _line(state, line, table, at)
    return _finish(state)


def combine(costs) -> dict:
    """Sum attempt costs per currency; complete only if every part is complete."""
    state = _empty()
    any_cost = False
    for cost in costs:
        any_cost = True
        state["complete"] &= cost["complete"]
        for item in cost["amounts"]:
            _add(state["amounts"], item["currency"], item["amount"])
        for name, part in cost["by_role"].items():
            target = _role_part(state, name)
            target["complete"] &= part["complete"]
            for item in part["amounts"]:
                _add(target["amounts"], item["currency"], item["amount"])
        state["unpriced_models"].update(cost["unpriced_models"])
        state["usage_incomplete"] |= cost["usage_incomplete"]
        for key in ("missing_ledgers", "legacy_ledgers", "attempts"):
            state[key] += cost[key]
    if not any_cost:
        state["complete"] = False
    return _finish(state)


def mean_cost(costs) -> dict:
    """Mean of complete costs per currency; incomplete costs are only counted."""
    sums, counts = {}, {}
    complete = partial = zero = 0
    for cost in costs:
        if cost is None or not cost["complete"]:
            partial += 1
            continue
        complete += 1
        zero += not cost["amounts"]
        for item in cost["amounts"]:
            _add(sums, item["currency"], item["amount"])
            counts[item["currency"]] = counts.get(item["currency"], 0) + 1
    return {
        "amounts": [
            {
                "currency": currency,
                "amount": sums[currency] / (counts[currency] + zero),
                "trials": counts[currency] + zero,
            }
            for currency in sorted(sums)
        ],
        "complete_trials": complete,
        "incomplete_trials": partial,
    }


def valid_counter(value) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= _MAX_COUNTER
