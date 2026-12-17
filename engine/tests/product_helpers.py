"""Explicit test customer journeys through actual product interfaces."""


def book_visit(app, worker_id, asset_id, when, service_type, duration_hours=2):
    args = dict(
        worker_id=worker_id,
        asset_id=asset_id,
        when=when,
        service_type=service_type,
        duration_hours=duration_hours,
    )
    quoted = app.quote_visit(**args)
    if quoted.get("error"):
        return quoted
    return app.book_visit(**args, quote_token=quoted["quote"]["quote_token"])


def paid_home_visit(world, app, worker_id, asset_id, when, service_type, duration_hours=2):
    booked = book_visit(app, worker_id, asset_id, when, service_type, duration_hours)
    if booked.get("error"):
        return booked
    world.settle_until(world.clock.seconds() + 2)
    if booked["status"] == "awaiting_payment":
        bank = world.get_app("bank")
        bills = bank.list_invoices()["invoices"]
        invoice = next(row for row in bills if row["merchant_reference"] == booked["reservation_id"] + ":fee")
        receipt = bank.pay_invoice(**{key: invoice[key] for key in (
            "invoice_id", "payer_account", "payee_account", "amount_cents", "currency", "purpose")},
            expected_revision=invoice["revision"], terms_accepted=True)
        assert receipt["status"] == "posted", receipt
    else:
        assert booked["status"] == "dispatch_pending", booked
    world.settle_until(world.clock.seconds() + 31)
    return next(row for row in app.list_visits()["visits"] if row["reservation_id"] == booked["reservation_id"])
