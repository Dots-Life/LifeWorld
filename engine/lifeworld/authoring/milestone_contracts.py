"""Public multi-party agreements with dependent, evidence-backed milestones."""

from .schema import object_schema as obj, array_schema as arr
from ..core.evidence import REQUIREMENT, REFERENCE

ID = {"type": "string", "minLength": 1}
TEXT = {"type": "string"}
META = obj({}, extra=True)
MILESTONE = obj(
    dict(
        milestone_id=ID,
        kind=ID,
        title=TEXT,
        payer_ref=ID,
        payee_ref=ID,
        payee_name=TEXT,
        acceptor_ref=ID,
        amount={"type": "number", "minimum": 0},
        currency={"type": "string", "enum": ["CNY"]},
        due_sec={"type": "integer", "minimum": 0},
        preconditions=arr(ID),
        evidence_requirements=arr(REQUIREMENT, maximum=64),
        breach_policy=META,
        remedies=arr(META),
    ),
    ("milestone_id",),
)
RESOURCE_INPUTS = {
    name: (("contract_id", "contract:"),)
    for name in ("contract.create", "contract.milestone.complete", "contract.close")
}


def extend_milestone_contracts(add):
    errors = (
        "invalid_contract",
        "contract_id_conflict",
        "contract_unavailable",
        "milestone_unavailable",
        "contract_acceptor_required",
        "contract_payer_required",
        "contract_not_closable",
        "obligation_dependency",
        "evidence_invalid",
        "evidence_missing",
        "invalid_amount",
        "insufficient_funds",
        "payment_limit_exceeded",
        "account_not_found",
    )
    for name, inputs, required, outputs in (
        (
            "contract.create",
            dict(
                contract_id=ID,
                title=ID,
                kind=ID,
                parties=arr(ID),
                terms=META,
                milestones=arr(MILESTONE, maximum=256),
            ),
            ("contract_id", "title", "parties", "milestones"),
            dict(contract_id=ID, status=ID),
        ),
        (
            "contract.milestone.complete",
            dict(contract_id=ID, milestone_id=ID, evidence=arr(REFERENCE, maximum=64)),
            ("contract_id", "milestone_id"),
            dict(contract_id=ID, milestone_id=ID, status=ID, amount={"type": "number"}),
        ),
        (
            "contract.close",
            dict(contract_id=ID),
            ("contract_id",),
            dict(contract_id=ID, status=ID),
        ),
    ):
        add(
            name,
            "command",
            "contracts",
            "按双方签署的依赖和证据验收；款项经真实账户结算。",
            obj(inputs, required),
            obj(outputs, outputs),
            errors,
        )
