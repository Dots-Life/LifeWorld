"""Owned financial truth projections; lifecycle metadata describes actual reducers."""

from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    event_trigger,
    scalar_field,
)


def record(kind, identity, fields, states, initial, terminal, effects):
    fields = {identity: "identifier", **fields}
    lifecycle = (
        BusinessLifecycle(
            "status",
            tuple(sorted(states)),
            (initial,) if isinstance(initial, str) else tuple(initial),
            tuple(sorted(terminal)),
            tuple(
                BusinessStateEffect(
                    event_trigger(event), before, after, before == after
                )
                for before, after, event in sorted(effects)
            ),
        )
        if states
        else BusinessLifecycle("", (), (), (), ())
    )
    return BusinessRecordContract(
        "payments." + kind,
        identity,
        tuple(scalar_field(name, "scalar." + fields[name]) for name in sorted(fields)),
        lifecycle,
        (
            BusinessProjection(
                "payment." + kind + ".read", kind, tuple(sorted(fields))
            ),
            *(
                (
                    BusinessProjection(
                        "payment.bills.list", "bills[]", tuple(sorted(fields))
                    ),
                )
                if kind == "bill"
                else ()
            ),
        ),
    )


BILLING_RECORDS = (
    record(
        "schedule",
        "schedule_id",
        dict(
            debtor_ref="identifier",
            creditor_ref="identifier",
            amount="number",
            currency="text",
            status="state",
        ),
        ("proposed", "active", "stopped"),
        "proposed",
        ("stopped",),
        (
            ("", "proposed", "PaymentScheduleProposed"),
            ("proposed", "proposed", "PaymentScheduleAccepted"),
            ("proposed", "active", "PaymentScheduleAccepted"),
            ("proposed", "stopped", "PaymentScheduleStopped"),
            ("active", "stopped", "PaymentScheduleStopped"),
        ),
    ),
    record(
        "bill",
        "bill_id",
        dict(
            schedule_id="identifier",
            debtor_ref="identifier",
            creditor_ref="identifier",
            amount="number",
            remaining="number",
            currency="text",
            status="state",
            due_sec="integer",
        ),
        ("due", "overdue", "paid"),
        ("due", "paid"),
        (),
        (
            ("", "due", "PaymentBillIssued"),
            ("", "paid", "PaymentBillIssued"),
            ("due", "overdue", "PaymentBillOverdue"),
            *(
                (state, after, "PaymentBillPaid")
                for state in ("due", "overdue")
                for after in (state, "paid")
            ),
            *(
                (state, after, "PaymentBillPaymentReversed")
                for state in ("due", "overdue", "paid")
                for after in ("due", "overdue")
            ),
        ),
    ),
    record(
        "transfer",
        "ref",
        dict(
            payer_ref="identifier",
            payee_ref="identifier",
            amount="number",
            currency="text",
            refunded="number",
            reversal_of="text",
            at_sec="integer",
        ),
        (),
        "",
        (),
        (),
    ),
)
