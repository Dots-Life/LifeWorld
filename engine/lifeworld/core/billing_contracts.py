"""Financial schedules and finite transfers share the payments fact owner."""

BILLING_EVENTS = {
    "PaymentScheduleProposed": dict(schedule="object"),
    "PaymentScheduleAccepted": dict(
        schedule_id="string", actor_ref="string", at_sec="integer"
    ),
    "PaymentScheduleStopped": dict(schedule_id="string", at_sec="integer"),
    "PaymentAutopayChanged": dict(
        schedule_id="string",
        enabled="boolean",
        max_amount="number",
        expires_at_sec="integer",
    ),
    "PaymentBillIssued": dict(bill="object", bill_id="string", debtor_ref="string", creditor_ref="string", amount="number", currency="string", due_sec="integer"),
    "PaymentBillOverdue": dict(
        bill_id="string", debtor_ref="string", creditor_ref="string", at_sec="integer"
    ),
    "PaymentBillPaid": dict(
        bill_id="string",
        transfer_ref="string",
        amount="number",
        debtor_ref="string",
        creditor_ref="string",
        at_sec="integer",
    ),
    "PaymentBillPaymentReversed": dict(
        bill_id="string",
        transfer_ref="string",
        amount="number",
        debtor_ref="string",
        creditor_ref="string",
        at_sec="integer",
    ),
    "PaymentBillAttemptFailed": dict(
        bill_id="string", reason="string", at_sec="integer"
    ),
    "PaymentTransferPosted": dict(
        ref="string",
        payer_ref="string",
        payee_ref="string",
        amount="number",
        currency="string",
        reversal_of="string",
        at_sec="integer",
    ),
}
