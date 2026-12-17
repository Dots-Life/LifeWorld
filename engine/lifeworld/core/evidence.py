"""Resolve versioned evidence through its state owner; never trust a type label."""

from copy import deepcopy
import hashlib
import json

from ..authoring.schema import array_schema, object_schema, validate_value

ID = {"type": "string", "minLength": 1}
VERSION = {"type": "integer", "minimum": 1}
CLAIMS = object_schema({}, extra={"type": ["string", "number", "boolean"]})
REQUIREMENT = object_schema(
    dict(
        key=ID,
        kind=ID,
        subject_ref=ID,
        issuer_ref=ID,
        claims=CLAIMS,
        current_version={"type": "boolean"},
    ),
    ("key", "kind", "subject_ref", "issuer_ref", "claims", "current_version"),
)
REFERENCE = object_schema(
    dict(key=ID, ref=ID, version=VERSION), ("key", "ref", "version")
)


class EvidenceRegistry:
    """Read adapters belong to canonical owners; this registry owns no facts."""

    def __init__(self):
        self.providers = {}

    def register(self, kind, reader, *, fields):
        owner = getattr(getattr(reader, "__self__", None), "name", "")
        if not owner or not kind or kind in self.providers or type(fields) is not dict:
            raise ValueError("evidence provider requires a unique kind and bound owner")
        self.providers[kind] = (owner, reader, deepcopy(fields))

    def requirements(self, rows):
        from ..kernel import CommandRejected

        try:
            validate_value(rows, array_schema(REQUIREMENT, maximum=64))
        except ValueError as exc:
            raise CommandRejected("invalid_evidence_requirement", str(exc)) from exc
        if len({row["key"] for row in rows}) != len(rows):
            raise CommandRejected(
                "invalid_evidence_requirement", "duplicate evidence key"
            )
        for row in rows:
            provider = self.providers.get(row["kind"])
            if provider is None or set(row["claims"]) - set(provider[2]):
                raise CommandRejected(
                    "invalid_evidence_requirement", "unknown owner or claim"
                )
            for name, value in row["claims"].items():
                try:
                    validate_value(value, {"type": provider[2][name]})
                except ValueError as exc:
                    raise CommandRejected(
                        "invalid_evidence_requirement", str(exc)
                    ) from exc
        return deepcopy(rows)

    def verify(self, requirements, references, *, at_sec):
        from ..kernel import CommandRejected

        requirements = self.requirements(requirements)
        try:
            validate_value(references, array_schema(REFERENCE, maximum=64))
        except ValueError as exc:
            raise CommandRejected("invalid_evidence", str(exc)) from exc
        supplied = {row["key"]: row for row in references}
        if len(supplied) != len(references) or set(supplied) != {
            r["key"] for r in requirements
        }:
            raise CommandRejected(
                "evidence_missing", "exactly the required evidence keys are needed"
            )
        receipts = []
        for requirement in requirements:
            reference = supplied[requirement["key"]]
            owner, reader, _ = self.providers[requirement["kind"]]
            fact = reader(reference["ref"], reference["version"])
            if (
                fact is None
                or not fact["valid"]
                or fact["subject_ref"] != requirement["subject_ref"]
                or fact["issuer_ref"] != requirement["issuer_ref"]
                or (
                    requirement["current_version"]
                    and fact["current_version"] != reference["version"]
                )
                or any(
                    fact["claims"].get(k) != v for k, v in requirement["claims"].items()
                )
            ):
                raise CommandRejected(
                    "evidence_invalid",
                    "evidence does not satisfy its owner-verified requirement",
                )
            encoded = json.dumps(
                fact, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            receipts.append(
                dict(
                    **reference,
                    kind=requirement["kind"],
                    owner=owner,
                    subject_ref=fact["subject_ref"],
                    issuer_ref=fact["issuer_ref"],
                    verified_at_sec=at_sec,
                    claims=deepcopy(fact["claims"]),
                    digest=hashlib.sha256(encoded.encode()).hexdigest(),
                )
            )
        return receipts

    def catalog(self):
        return [
            dict(kind=kind, owner=row[0], fields=deepcopy(row[2]))
            for kind, row in sorted(self.providers.items())
        ]
