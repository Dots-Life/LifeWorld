"""Read accepted terms through the contract owner; never infer consent from a role."""

from ..authoring.life_contracts import TERM_FIELDS, TERM_PARTIES
from ..authoring.schema import object_schema, validate_value
from ..kernel import CommandRejected


def validate_terms(kind, terms, parties):
    if kind not in TERM_FIELDS:
        return
    try:
        validate_value(
            terms,
            object_schema(TERM_FIELDS[kind], TERM_FIELDS[kind]),
            path="contract.terms",
        )
    except ValueError as exc:
        raise CommandRejected("invalid_terms", str(exc)) from exc
    expected = [terms[key] for key in TERM_PARTIES[kind]]
    if len(set(expected)) != 2 or set(parties) != set(expected):
        raise CommandRejected(
            "invalid_terms", "terms require exactly their two distinct parties"
        )
    if "ends_at_sec" in terms and terms["ends_at_sec"] <= terms["starts_at_sec"]:
        raise CommandRejected("invalid_terms", "a nonempty term interval is required")


def signed_terms(ctx, contract_id, kind):
    contract = ctx.get_system("contracts").get(contract_id)
    if not contract or contract["kind"] != kind:
        raise CommandRejected(
            "terms_not_found", "the specified kind of contract is required"
        )
    validate_terms(kind, contract["terms"], contract["parties"])
    if contract["status"] != "active" or set(contract["signatures"]) != set(
        contract["parties"]
    ):
        raise CommandRejected(
            "terms_state", "both parties must sign before performance"
        )
    return contract["terms"]


def validate_command(command):
    from ..authoring.contracts import capability

    try:
        capability(command.kind, kind="command").validate_input(command.payload)
    except ValueError as exc:
        raise CommandRejected("invalid_terms", str(exc)) from exc


def require_party(command, *parties):
    if command.actor_ref not in parties:
        raise CommandRejected(
            "terms_forbidden", "this action requires an actual contractual party"
        )
