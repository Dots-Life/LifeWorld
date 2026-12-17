"""Public billing terms, consent, payment, and civil recurrence interfaces."""

from .schema import object_schema as obj, array_schema as arr, nullable
from ..core.recurrence import RECURRENCE_SCHEMA

ID = {"type": "string", "minLength": 1}
S = {"type": "string"}
TIME = {"type": "integer", "minimum": 0}
MONEY = {"type": "number", "minimum": 0}
CURRENCY = {"type": "string", "enum": ["CNY"]}
META = obj({}, extra=True)
SCHEDULE_FIELDS = dict(
    schedule_id=ID,
    debtor_ref=ID,
    creditor_ref=ID,
    amount=MONEY,
    currency=CURRENCY,
    description=ID,
    recurrence=RECURRENCE_SCHEMA,
    grace_sec=TIME,
)
RESOURCE_INPUTS = {
    **{
        name: (("schedule_id", "payment-schedule:"),)
        for name in (
            "payment.schedule.propose",
            "payment.schedule.accept",
            "payment.schedule.stop",
            "payment.schedule.read",
            "payment.autopay.set",
        )
    },
    **{
        name: (("bill_id", "bill:"),)
        for name in ("payment.bill.read", "payment.bill.pay")
    },
    "payment.transfer": (("payer_ref", "account:"), ("payee_ref", "account:")),
    "payment.transfer.refund": (("original_ref", "transfer:"),),
    "payment.transfer.read": (("ref", "transfer:"),),
}


def extend_billing_contracts(add):
    errors = (
        "invalid_billing",
        "billing_forbidden",
        "billing_not_found",
        "billing_state",
        "billing_exists",
        "invalid_recurrence",
        "account_not_found",
        "currency_mismatch",
        "insufficient_funds",
        "payment_limit_exceeded",
        "invalid_amount",
        "payment_already_posted",
        "refund_exceeds_payment",
    )

    def cmd(name, inputs, outputs):
        add(
            name,
            "command",
            "payments",
            "按明确同意的条款计费和结算；失败保留欠款。",
            obj(inputs, inputs),
            obj(outputs, outputs),
            errors,
        )

    cmd("payment.schedule.propose", SCHEDULE_FIELDS, dict(schedule_id=ID, status=S))
    for action in ("accept", "stop"):
        cmd(
            "payment.schedule." + action,
            dict(schedule_id=ID),
            dict(schedule_id=ID, status=S),
        )
    cmd(
        "payment.autopay.set",
        dict(
            schedule_id=ID,
            enabled={"type": "boolean"},
            max_amount=MONEY,
            expires_at_sec=TIME,
        ),
        dict(schedule_id=ID, enabled={"type": "boolean"}),
    )
    cmd(
        "payment.bill.pay",
        dict(bill_id=ID, transfer_ref=ID, amount=MONEY),
        dict(bill_id=ID, remaining=MONEY),
    )
    cmd(
        "payment.transfer",
        dict(ref=ID, payer_ref=ID, payee_ref=ID, amount=MONEY, currency=CURRENCY),
        dict(ref=ID, status=S),
    )
    cmd(
        "payment.transfer.refund",
        dict(original_ref=ID, ref=ID, amount=MONEY),
        dict(ref=ID, status=S),
    )
    for suffix, key, output in (
        ("schedule", "schedule_id", "schedule"),
        ("bill", "bill_id", "bill"),
        ("transfer", "ref", "transfer"),
    ):
        add(
            "payment." + suffix + ".read",
            "query",
            "payments",
            "双方读取真实条款、账单或结算历史。",
            obj({key: ID}, (key,)),
            obj({output: nullable(META)}, (output,)),
        )
    add(
        "payment.bills.list",
        "query",
        "payments",
        "读取本人参与的账单。",
        obj({}, ()),
        obj({"bills": arr(META)}, ("bills",)),
    )
    result_fields = {
        **{
            key: S
            for key in (
                "payment_ref",
                "source_kind",
                "payer_ref",
                "payee_ref",
                "currency",
                "status",
                "reversal_of",
                "contract_id",
                "milestone_id",
            )
        },
        **{
            key: MONEY
            for key in ("amount", "paid_amount", "refunded_amount", "net_paid_amount")
        },
    }
    add(
        "payment.results.read",
        "query",
        "payments",
        "按实际付款引用或合同读取金额、付款人与收款人、已付/已退款/净额；无参数仅列出有权读取的实际支付记录，订单应传自己的payment_ref。",
        obj({"payment_ref": ID, "contract_id": ID}, ()),
        obj({"results": arr(obj(result_fields, result_fields))}, ("results",)),
        ("payment_result_inconsistent",),
    )
    add(
        "temporal.recurrence.read",
        "query",
        "temporal",
        "按原始锚点和公共日历读取指定期次，不推进世界。",
        obj(dict(rule=RECURRENCE_SCHEMA, index=TIME), ("rule", "index")),
        obj(dict(index=TIME, due_at=nullable(S)), ("index", "due_at")),
        ("invalid_recurrence", "calendar_not_found"),
    )
