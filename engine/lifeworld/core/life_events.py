"""Owner-admitted financial measurements and real employment/occupancy facts."""

LIFE_EVENTS = {
    "MeterAccountOpened": ("payments", dict(meter="object")),
    "MeterReadingRecorded": ("payments", dict(meter_id="string", reading="object")),
    "MeterConsumptionBilled": (
        "payments",
        dict(
            meter_id="string",
            reading_id="string",
            bill_id="string",
            quantity="integer",
            amount_cents="integer",
            charge_numerator="integer",
        ),
    ),
    "DebtOpened": ("payments", dict(debt="object")),
    "DebtInterestAccrued": (
        "payments",
        dict(debt_id="string", at_sec="integer", interest_numerator="integer"),
    ),
    "DebtRepaid": (
        "payments",
        dict(
            debt_id="string",
            transfer_ref="string",
            allocation="object",
            at_sec="integer",
        ),
    ),
    "EmploymentStarted": ("workforce", dict(employment="object")),
    "EmploymentEnded": (
        "workforce",
        dict(employment_id="string", at_sec="integer", reason="string"),
    ),
    "LeaseStarted": ("assets", dict(lease="object")),
    "LeaseHandoverConfirmed": (
        "assets",
        dict(
            lease_id="string", party_ref="string", condition="string", at_sec="integer"
        ),
    ),
    "LeaseReturnConfirmed": (
        "assets",
        dict(
            lease_id="string", party_ref="string", condition="string", at_sec="integer"
        ),
    ),
    "LeaseDepositLinked": ("assets", dict(lease_id="string", transfer_ref="string")),
}
