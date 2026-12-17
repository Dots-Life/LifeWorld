"""Published truth records for the supported contractual living mechanisms."""

from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    STATELESS_LIFECYCLE,
    event_trigger,
    scalar_field,
)


def lifecycle(states, initial, terminal, effects):
    return BusinessLifecycle(
        "status",
        tuple(sorted(states)),
        (initial,),
        tuple(sorted(terminal)),
        tuple(
            BusinessStateEffect(event_trigger(event), before, after, before == after)
            for before, after, event in sorted(effects)
        ),
    )


def record(owner, kind, identity, fields, query, state=STATELESS_LIFECYCLE):
    fields = {identity: "identifier", **fields}
    return BusinessRecordContract(
        owner + "." + kind,
        identity,
        tuple(
            scalar_field(key, "scalar." + value)
            for key, value in sorted(fields.items())
        ),
        state,
        (BusinessProjection(query, kind, tuple(sorted(fields))),),
    )


METER = record(
    "payments",
    "meter",
    "meter_id",
    dict(contract_id="identifier", billed_cents="integer", charge_numerator="integer"),
    "payment.meter.read",
)
DEBT = record(
    "payments",
    "debt",
    "debt_id",
    dict(
        contract_id="identifier",
        principal_cents="integer",
        fee_cents="integer",
        interest_cents="integer",
        status="state",
    ),
    "payment.debt.read",
    lifecycle(
        ("active", "overdue", "settled"),
        "active",
        ("settled",),
        (
            ("", "active", "DebtOpened"),
            ("active", "active", "DebtInterestAccrued"),
            ("active", "overdue", "DebtInterestAccrued"),
            ("overdue", "overdue", "DebtInterestAccrued"),
            *(
                (before, after, "DebtRepaid")
                for before, after in (
                    ("active", "active"),
                    ("active", "settled"),
                    ("overdue", "overdue"),
                    ("overdue", "settled"),
                )
            ),
        ),
    ),
)
EMPLOYMENT = record(
    "workforce",
    "employment",
    "employment_id",
    dict(
        worker_ref="identifier",
        organization_ref="identifier",
        role="text",
        status="state",
    ),
    "workforce.employment.read",
    lifecycle(
        ("active", "ended"),
        "active",
        ("ended",),
        (
            ("", "active", "EmploymentStarted"),
            ("active", "ended", "EmploymentEnded"),
        ),
    ),
)
LEASE = record(
    "assets",
    "lease",
    "lease_id",
    dict(contract_id="identifier", status="state"),
    "asset.lease.read",
    lifecycle(
        ("awaiting_handover", "occupied", "return_pending", "returned"),
        "awaiting_handover",
        ("returned",),
        (
            ("", "awaiting_handover", "LeaseStarted"),
            ("awaiting_handover", "awaiting_handover", "LeaseHandoverConfirmed"),
            ("awaiting_handover", "occupied", "LeaseHandoverConfirmed"),
            ("occupied", "return_pending", "LeaseReturnConfirmed"),
            ("return_pending", "return_pending", "LeaseReturnConfirmed"),
            ("return_pending", "returned", "LeaseReturnConfirmed"),
        ),
    ),
)
CONTRACT = record(
    "contracts",
    "contract",
    "contract_id",
    dict(owner_ref="identifier", kind="text", status="state"),
    "contract.read",
    lifecycle(
        ("pending_signature", "active", "closed"),
        "pending_signature",
        ("closed",),
        (
            ("", "pending_signature", "ContractCreated"),
            ("pending_signature", "pending_signature", "ContractSigned"),
            ("pending_signature", "active", "ContractSigned"),
            ("pending_signature", "closed", "ContractClosed"),
            ("active", "closed", "ContractClosed"),
        ),
    ),
)
