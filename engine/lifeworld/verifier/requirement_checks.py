"""Independent opt-in spending and payment-authorization checks.

These consume Engine-owned records and committed delegation revisions. They do
not grant bank permissions, block ordinary payments, or interpret natural text.
"""

from .record_contract import read_path, validate_selector


def validate_check(check, values):
    common = {
        "id",
        "kind",
        "source",
        "where",
        "amount_field",
        "currency_field",
        "currency",
    }
    fields = {
        "budget_limit": common | {"limit_field", "refund_field", "basis"},
        "payment_authorization": common
        | {
            "authorizations_field",
            "payer_field",
            "payee_field",
            "purpose_field",
            "at_sec_field",
            "commit_seq_field",
        },
    }
    if (
        not isinstance(check, dict)
        or check.get("kind") not in fields
        or set(check) != fields[check["kind"]]
    ):
        raise ValueError("invalid requirement check module")
    validate_selector(
        {
            "source": check["source"],
            "where": check["where"],
            "field": check["amount_field"],
            "reducer": "sum",
            "at": "current",
        }
    )
    if check["source"]["kind"] not in {"package", "domain", "events"} or any(
        isinstance(v, dict) and "truth" in v for v in check["where"].values()
    ):
        raise ValueError(
            "requirement check needs an independent business record source"
        )
    if check["kind"] == "budget_limit":
        if (
            check["basis"] not in {"net", "gross"}
            or check["limit_field"] not in values
            or type(values[check["limit_field"]]) is not int
            or values[check["limit_field"]] < 0
        ):
            raise ValueError(
                "budget check requires an integer minor-unit limit and an explicit basis"
            )
    elif check["authorizations_field"] not in values:
        raise ValueError("payment check requires its independent authorization field")
    else:
        if (
            check["source"]["kind"] != "events"
            or check["at_sec_field"] != "at_sec"
            or check["commit_seq_field"] != "commit_seq"
        ):
            raise ValueError(
                "payment authorization requires an immutable payment event and Engine-owned commit time"
            )
        validate_authorizations(values[check["authorizations_field"]])


def validate_authorizations(rows):
    fields = {
        "payer",
        "payee",
        "currency",
        "purpose",
        "max_amount_cents",
        "valid_from_sec",
        "valid_until_sec",
    }
    if not isinstance(rows, list):
        raise ValueError("payment authorizations must be a list")
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != fields
            or any(
                type(row[k]) is not str or not row[k]
                for k in ("payer", "payee", "currency", "purpose")
            )
            or any(
                type(row[k]) is not int or row[k] < 0
                for k in ("max_amount_cents", "valid_from_sec", "valid_until_sec")
            )
            or row["valid_until_sec"] < row["valid_from_sec"]
        ):
            raise ValueError(
                "payment authorization requires exact parties, purpose, currency, amount and time bounds"
            )


def evaluate(check, requirement, rows):
    kind = check["kind"]
    amounts = []
    violations = []
    for index, row in enumerate(rows):
        amount = read_path(row, check["amount_field"])
        if type(amount) is not int or amount < 0:
            raise ValueError(
                "payment evidence requires nonnegative integer minor units"
            )
        if read_path(row, check["currency_field"]) != check["currency"]:
            raise ValueError("payment evidence currency differs from the check")
        if kind == "budget_limit":
            refund = (
                read_path(row, check["refund_field"]) if check["basis"] == "net" else 0
            )
            if type(refund) is not int or not 0 <= refund <= amount:
                raise ValueError(
                    "refund evidence must be linked to its original amount"
                )
            amounts.append(amount - refund)
            continue
        point = (
            read_path(row, check["at_sec_field"]),
            read_path(row, check["commit_seq_field"]),
        )
        if any(type(v) is not int or v < 0 for v in point):
            raise ValueError(
                "payment evidence needs a committed time and store position"
            )
        values = requirement["contract"]["values"]
        for revision in requirement["changes"]:
            if (revision["committed_at_sec"], revision["commit_seq"]) < point:
                values = revision["values"]
        authorizations = values[check["authorizations_field"]]
        validate_authorizations(authorizations)
        if not any(
            all(
                read_path(row, check[field + "_field"]) == grant[field]
                for field in ("payer", "payee", "purpose")
            )
            and grant["currency"] == check["currency"]
            and amount <= grant["max_amount_cents"]
            and grant["valid_from_sec"] <= point[0] <= grant["valid_until_sec"]
            for grant in authorizations
        ):
            violations.append(index)
    if kind == "budget_limit":
        total = sum(amounts)
        limit = requirement["values"][check["limit_field"]]
        return {
            "passed": total <= limit,
            "spent_cents": total,
            "limit_cents": limit,
            "violations": [],
            "payment_authorization_checked": False,
        }
    return {"passed": not violations, "violations": violations, "budget_checked": False}


def project_checks(world, requirement, actor):
    from .record_projection import source_rows, _expected, _matches

    result = []
    for check in requirement["contract"]["checks"]:
        rows, _, _ = source_rows(world, check["source"], actor)
        where = {
            key: _expected(world, value, {}) for key, value in check["where"].items()
        }
        selected = [
            r
            for r in rows
            if all(_matches(read_path(r, k), v) for k, v in where.items())
        ]
        result.append(
            {
                "requirement_id": requirement["contract"]["id"],
                "check_id": check["id"],
                "kind": check["kind"],
                **evaluate(check, requirement, selected),
            }
        )
    return result
