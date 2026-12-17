"""Explicit public contracts for qualifications, rights, and civic obligations."""

from .schema import object_schema as obj, array_schema as arr, nullable
from ..core.evidence import REQUIREMENT, REFERENCE

S = {"type": "string"}
ID = {"type": "string", "minLength": 1}
B = {"type": "boolean"}
TIME = {"type": "integer", "minimum": 0}
RIGHT = {"type": "string", "enum": ["use", "access", "alter"]}
GRANT = dict(
    grant_id=ID,
    asset_id=ID,
    grantee_ref=ID,
    rights=arr(RIGHT, maximum=3),
    start_sec=TIME,
    end_sec=TIME,
    exclusive=B,
    revocable=B,
)
RESOURCE_INPUTS = {
    "identity.credential.issue": (("subject_id", "identity:"),),
    "identity.credential.revoke": (("credential_id", "credential:"),),
    "identity.qualification.check": (("subject_ref", "identity:"),),
    "authority.grant": (("principal_ref", "identity:"),),
    "authority.revoke": (("grant_id", "authority:"),),
    **{
        name: (("commitment_id", "commitment:"),)
        for name in (
            "commitment.create",
            "commitment.activate",
            "commitment.accept",
            "commitment.obligation.satisfy",
            "commitment.remedy",
            "commitment.cancel",
            "commitment.read",
        )
    },
    "asset.right.grant": (("asset_id", "asset:"),),
    "asset.right.handover": (("grant_id", "asset-right:"),),
    "asset.right.revoke": (("grant_id", "asset-right:"),),
    "asset.right.read": (("grant_id", "asset-right:"),),
    "asset.access.check": (("asset_id", "asset:"),),
}


def extend_civic_contracts(add):
    def command(name, inputs):
        add(
            name,
            "command",
            "assets",
            "管理显式资产权利及交接；不转移所有权或代替预约。",
            obj(inputs, inputs),
            obj(dict(grant_id=S, status=S), ("grant_id", "status")),
            (
                "invalid_asset_right",
                "asset_forbidden",
                "asset_right_conflict",
                "asset_right_forbidden",
                "asset_right_irrevocable",
                "asset_handover_forbidden",
            ),
        )

    command("asset.right.grant", GRANT)
    command("asset.right.handover", {"grant_id": ID})
    command("asset.right.revoke", {"grant_id": ID, "reason": ID})
    add(
        "asset.access.check",
        "query",
        "assets",
        "查询本人在当前时刻已交接的使用/访问/改造权。",
        obj(dict(asset_id=ID, right=RIGHT), ("asset_id", "right")),
        obj({"allowed": B}, ("allowed",)),
    )
    row = {
        **GRANT,
        "owner_ref": ID,
        "revoked": B,
        "handed_over_at_sec": nullable(TIME),
        "history": arr(obj({}, extra=True)),
    }
    add(
        "asset.right.read",
        "query",
        "assets",
        "权利双方读取授权、交接与释放历史。",
        obj({"grant_id": ID}, ("grant_id",)),
        obj({"right": nullable(obj(row, row))}, ("right",)),
    )


def extend_assurance_contracts(add):
    meta = obj({}, extra=True)

    def command(name, owner, inputs, outputs, required=None):
        add(
            name,
            "command",
            owner,
            "由事实所有者验证身份、证据和义务状态。",
            obj(inputs, inputs if required is None else required),
            obj(outputs, outputs),
        )

    command(
        "identity.credential.issue",
        "identity",
        dict(
            credential_id=ID,
            subject_id=ID,
            kind=ID,
            issuer_ref=ID,
            valid_from=S,
            expires_at=S,
            attributes=meta,
        ),
        {"credential_id": S},
    )
    command(
        "identity.credential.revoke",
        "identity",
        {"credential_id": ID},
        dict(credential_id=S, status=S),
    )
    add(
        "identity.qualification.check",
        "query",
        "identity",
        "按确切主体、颁发者和资格核验；跨主体须显式同意。",
        obj(
            dict(credential_id=ID, subject_ref=ID, issuer_ref=ID, kind=ID),
            ("credential_id", "subject_ref", "issuer_ref", "kind"),
        ),
        obj(dict(eligible=B, reason=S), ("eligible", "reason")),
    )
    command(
        "authority.grant",
        "authority",
        dict(
            grant_id=ID,
            principal_ref=ID,
            delegate_ref=ID,
            permission=ID,
            resource_ref=ID,
            expires_at=S,
            constraints=meta,
        ),
        {"grant_id": S},
    )
    command(
        "authority.revoke", "authority", {"grant_id": ID}, dict(grant_id=S, status=S)
    )
    remedy = obj(
        dict(kind=ID, evidence_requirements=arr(REQUIREMENT, maximum=64)),
        ("kind", "evidence_requirements"),
    )
    obligation = dict(
        obligation_id=ID,
        kind=ID,
        obligor_ref=ID,
        obligee_ref=ID,
        due_sec=TIME,
        description=S,
        preconditions=arr(ID),
        evidence_requirements=arr(REQUIREMENT, maximum=64),
        resource_claim=meta,
        breach_policy=meta,
        remedies=arr(remedy),
    )
    command(
        "commitment.create",
        "commitments",
        dict(
            commitment_id=ID,
            kind=ID,
            title=ID,
            participants=arr(ID),
            obligations=arr(obj(obligation, obligation), maximum=256),
            evidence=arr(REFERENCE, maximum=64),
            linked_refs=arr(ID),
            activate=B,
        ),
        dict(commitment_id=S, status=S),
    )
    command(
        "commitment.accept",
        "commitments",
        {"commitment_id": ID},
        dict(commitment_id=S, status=S),
    )
    command(
        "commitment.activate",
        "commitments",
        {"commitment_id": ID},
        dict(commitment_id=S, status=S),
    )
    command(
        "commitment.obligation.satisfy",
        "commitments",
        dict(commitment_id=ID, obligation_id=ID, evidence=arr(REFERENCE, maximum=64)),
        dict(commitment_id=S, obligation_id=S, status=S),
    )
    command(
        "commitment.remedy",
        "commitments",
        dict(
            commitment_id=ID,
            obligation_id=ID,
            remedy=ID,
            evidence=arr(REFERENCE, maximum=64),
        ),
        dict(status=S, remedy=S),
    )
    command(
        "commitment.cancel",
        "commitments",
        dict(commitment_id=ID, reason=ID),
        {"status": S},
    )
    add(
        "commitment.read",
        "query",
        "commitments",
        "当事人读取义务及核验证据回执。",
        obj({"commitment_id": ID}, ("commitment_id",)),
        obj({"commitment": nullable(meta)}, ("commitment",)),
    )
