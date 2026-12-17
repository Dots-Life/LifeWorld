"""Signed living arrangements and measured financial obligations.

These schemas define supported terms, not jurisdictional legal defaults. Content
packages select rates, timing and parties explicitly; signatures never imply debit.
"""

from .schema import object_schema as obj, nullable
from ..core.recurrence import RECURRENCE_SCHEMA

ID = {"type": "string", "minLength": 1}
S = {"type": "string"}
TIME = {"type": "integer", "minimum": 0}
CENTS = {"type": "integer", "minimum": 0}
POS = {"type": "integer", "minimum": 1}
CURRENCY = {"type": "string", "enum": ["CNY"]}
META = obj({}, extra=True)

TERM_FIELDS = {
    "metered_service": dict(
        customer_ref=ID,
        provider_ref=ID,
        meter_ref=ID,
        unit=ID,
        unit_price_cents=POS,
        quantity_scale=POS,
        starts_at_sec=TIME,
        ends_at_sec=TIME,
        payment_window_sec=TIME,
        currency=CURRENCY,
    ),
    "loan": dict(
        borrower_ref=ID,
        lender_ref=ID,
        principal_cents=POS,
        annual_rate_bps={"type": "integer", "minimum": 0, "maximum": 10000},
        origination_fee_cents=CENTS,
        maturity_sec=TIME,
        currency=CURRENCY,
        interest_basis={"type": "string", "enum": ["actual_seconds_365_simple"]},
        repayment_order={"type": "string", "enum": ["fees_interest_principal"]},
    ),
    "employment": dict(
        worker_ref=ID,
        organization_ref=ID,
        role=ID,
        place_id=S,
        starts_at_sec=TIME,
        ends_at_sec=TIME,
        salary_cents=POS,
        salary_recurrence=RECURRENCE_SCHEMA,
        grace_sec=TIME,
        currency=CURRENCY,
    ),
    "rental": dict(
        tenant_ref=ID,
        landlord_ref=ID,
        asset_id=ID,
        starts_at_sec=TIME,
        ends_at_sec=TIME,
        rent_cents=POS,
        rent_recurrence=RECURRENCE_SCHEMA,
        grace_sec=TIME,
        deposit_cents=CENTS,
        currency=CURRENCY,
    ),
}
TERM_PARTIES = {
    "metered_service": ("customer_ref", "provider_ref"),
    "loan": ("borrower_ref", "lender_ref"),
    "employment": ("worker_ref", "organization_ref"),
    "rental": ("tenant_ref", "landlord_ref"),
}

RESOURCE_INPUTS = {}


def extend_life_contracts(add):
    errors = (
        "invalid_terms",
        "terms_not_found",
        "terms_forbidden",
        "terms_state",
        "terms_conflict",
        "invalid_reading",
        "invalid_amount",
        "insufficient_funds",
        "payment_limit_exceeded",
        "payment_already_posted",
        "billing_forbidden",
        "asset_right_conflict",
        "financial_transfer_bound",
    )

    def cmd(name, owner, fields, output, resources):
        RESOURCE_INPUTS[name] = resources
        add(
            name,
            "command",
            owner,
            "按已签条款记录实际履约；付款仍须资金所有者授权。",
            obj(fields, fields),
            obj(output, output),
            errors,
        )

    def read(name, owner, key, result, prefix):
        RESOURCE_INPUTS[name] = ((key, prefix),)
        add(
            name,
            "query",
            owner,
            "当事人读取既有事实，不采样、不计费。",
            obj({key: ID}, (key,)),
            obj({result: nullable(META)}, (result,)),
            errors,
        )

    cmd(
        "contract.terms.propose",
        "contracts",
        dict(
            contract_id=ID,
            kind={"type": "string", "enum": sorted(TERM_FIELDS)},
            title=ID,
            parties={"type": "array", "items": ID, "minItems": 2},
            terms=META,
        ),
        dict(contract_id=ID, status=S),
        (("contract_id", "contract:"),),
    )
    cmd(
        "contract.sign",
        "contracts",
        dict(contract_id=ID),
        dict(contract_id=ID, status=S),
        (("contract_id", "contract:"),),
    )
    read("contract.read", "contracts", "contract_id", "contract", "contract:")

    for group, owner, identity, prefix in (
        ("payment.meter", "payments", "meter_id", "meter:"),
        ("payment.debt", "payments", "debt_id", "debt:"),
        ("workforce.employment", "workforce", "employment_id", "employment:"),
        ("asset.lease", "assets", "lease_id", "lease:"),
    ):
        action = "open" if owner == "payments" else "start"
        fields = {identity: ID, "contract_id": ID}
        if group == "payment.debt":
            fields["transfer_ref"] = ID
        cmd(
            group + "." + action,
            owner,
            fields,
            {identity: ID, "status": S},
            ((identity, prefix), ("contract_id", "contract:")),
        )
        read(group + ".read", owner, identity, group.split(".")[-1], prefix)

    cmd(
        "payment.meter.reading.record",
        "payments",
        dict(meter_id=ID, reading_id=ID, observed_at_sec=TIME, quantity=TIME),
        dict(meter_id=ID, reading_id=ID),
        (("meter_id", "meter:"),),
    )
    cmd(
        "payment.meter.bill",
        "payments",
        dict(meter_id=ID, reading_id=ID, bill_id=ID),
        dict(bill_id=ID, amount_cents=CENTS),
        (("meter_id", "meter:"), ("bill_id", "bill:")),
    )
    cmd(
        "payment.debt.accrue",
        "payments",
        dict(debt_id=ID),
        dict(debt_id=ID, interest_cents=CENTS),
        (("debt_id", "debt:"),),
    )
    cmd(
        "payment.debt.repay",
        "payments",
        dict(debt_id=ID, transfer_ref=ID, amount_cents=POS),
        dict(debt_id=ID, status=S, allocation=META),
        (("debt_id", "debt:"),),
    )
    cmd(
        "workforce.employment.end",
        "workforce",
        dict(employment_id=ID, reason=ID),
        dict(employment_id=ID, status=S),
        (("employment_id", "employment:"),),
    )
    for action in ("handover", "return"):
        cmd(
            "asset.lease." + action,
            "assets",
            dict(lease_id=ID, condition=ID),
            dict(lease_id=ID, status=S),
            (("lease_id", "lease:"),),
        )
    cmd(
        "asset.lease.deposit.pay",
        "assets",
        dict(lease_id=ID, transfer_ref=ID),
        dict(lease_id=ID, status=S),
        (("lease_id", "lease:"),),
    )
    cmd(
        "asset.lease.deposit.refund",
        "assets",
        dict(lease_id=ID, transfer_ref=ID, amount_cents=POS),
        dict(lease_id=ID, status=S),
        (("lease_id", "lease:"),),
    )


# Make routing validation available before capability construction (no lazy mutations).
def _resource_map():
    extend_life_contracts(lambda *args: None)


_resource_map()
