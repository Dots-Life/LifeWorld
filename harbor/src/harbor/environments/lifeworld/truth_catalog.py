"""The World-owned catalog of registered verifier truths.

This module is the shared contract between the World engine, which projects
these truths, and the Harbor verifier, which scores from them. It is mirrored
byte-for-byte into Harbor by ``scripts/mirror_evaluation_schema.py``, so it
must stay free of engine imports: it reads the canonical catalog corpus and
validates its shape, and nothing else.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any


VERIFIER_TRUTH_CATALOG_SCHEMA_ID = "lifeworld.verifier-truth-catalog"
_CATALOG_RELATIVE = Path("contracts") / "lifeworld" / "verifier-truths" / "corpus.json"
_QUALIFIED = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
# An owner is a System name, and C-02 derives it verbatim -- so the pattern must
# admit the same characters a System name can have. Excluding underscores made
# every truth from service_execution or supply_chain unrepresentable, which read
# as "that domain has no truths" rather than as a naming rule.
_OWNER_REF = re.compile(r"(?:domain|controller):[a-z][a-z0-9_-]*")
_VALUE_SCHEMAS = frozenset(
    {"scalar.boolean", "scalar.integer", "scalar.number", "scalar.text"}
)
_RESULT_PATH = re.compile(r"[a-z][a-z0-9_]*\[\]")

# Reducers turn the rows an owner query returns into one typed value. Each is
# pure and total: given the same rows it yields the same value, and it never
# reaches back into World state. The value schema a reducer can produce is
# fixed here so a catalog entry cannot claim, say, a boolean count.
_REDUCER_VALUE_SCHEMAS = {
    "any": "scalar.boolean",
    "none": "scalar.boolean",
    "count": "scalar.integer",
    "minimum": "scalar.number",
    "maximum": "scalar.number",
    "sum": "scalar.number",
}
# Sources that do not read a business record. Each names a controller-owned or
# engine-owned view whose shape the runtime already guarantees, so they carry no
# query/predicate of their own.
_DIRECT_SOURCE_KINDS = frozenset(
    {
        "agent_final_message",
        "actor_ledger",
        "delivery_ledger",
        "controller_call_log",
        "world_clock",
    }
)
# Controller-owned ledgers expose a fixed set of named views. Naming them here
# rather than letting a catalog entry describe a query keeps Task Packages out
# of the business of reading runtime internals.
_LEDGER_VIEWS = {
    "actor_ledger": {
        "user_message_count": "scalar.integer",
        "user_question_count": "scalar.integer",
        "user_dialogue_ledger": "scalar.text",
        "user_reply_text": "scalar.text",
        "followup_assistance_count": "scalar.integer",
        "invalid_model_call_count": "scalar.integer",
        "failure_count": "scalar.integer",
        "policy_failure_count": "scalar.integer",
    },
    "delivery_ledger": {
        "all_messages_delivered": "scalar.boolean",
    },
    "controller_call_log": {
        "policy_read_before_care_booking": "scalar.boolean",
        "application_call_receipts": "scalar.text",
    },
}


class VerifierTruthContractError(ValueError):
    """The canonical catalog or one typed projection violates its contract."""


def _exact_object(value: Any, fields: set[str], *, label: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise VerifierTruthContractError(f"{label} must be an exact object")
    if set(value) != fields:
        raise VerifierTruthContractError(
            f"{label} fields must be exactly {sorted(fields)}"
        )
    return value


def _canonical_string(value: Any, *, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise VerifierTruthContractError(f"{label} must be a canonical string")
    return value


@dataclass(frozen=True)
class VerifierTruthDefinition:
    truth_ref: str
    owner_ref: str
    value_schema: str
    objective_eligible: bool
    source: dict[str, Any]

    def __post_init__(self) -> None:
        if not _QUALIFIED.fullmatch(self.truth_ref):
            raise VerifierTruthContractError("truth_ref must be qualified")
        if not _OWNER_REF.fullmatch(self.owner_ref):
            raise VerifierTruthContractError("owner_ref is invalid")
        if self.value_schema not in _VALUE_SCHEMAS:
            raise VerifierTruthContractError("value_schema is not registered")
        if type(self.objective_eligible) is not bool:
            raise VerifierTruthContractError("objective_eligible must be boolean")
        if type(self.source) is not dict:
            raise VerifierTruthContractError("truth source must be an exact object")

        kind = self.source.get("kind")
        if kind in _DIRECT_SOURCE_KINDS:
            self._validate_direct_source(kind)
            return
        if kind != "business_projection":
            raise VerifierTruthContractError("truth source kind is not registered")
        _exact_object(
            self.source,
            {
                "kind",
                "record_type",
                "query",
                "result_path",
                "reducer",
                "predicate",
            },
            label=self.truth_ref,
        )
        for field in ("record_type", "query", "result_path", "reducer"):
            _canonical_string(self.source[field], label=f"{self.truth_ref}.{field}")
        if not _RESULT_PATH.fullmatch(self.source["result_path"]):
            raise VerifierTruthContractError(
                "business projection result_path is outside the closed record-list grammar"
            )
        reducer = self.source["reducer"]
        expected_schema = _REDUCER_VALUE_SCHEMAS.get(reducer)
        if expected_schema is None:
            raise VerifierTruthContractError(
                f"unregistered business projection reducer: {reducer!r}"
            )
        if self.value_schema != expected_schema:
            raise VerifierTruthContractError(
                f"reducer {reducer!r} produces {expected_schema}, "
                f"not {self.value_schema}"
            )
        self._validate_predicate(reducer)

    def _validate_direct_source(self, kind: str) -> None:
        """Check the owner/shape rules for a source that reads no business record."""
        if kind == "agent_final_message":
            _exact_object(self.source, {"kind"}, label=self.truth_ref)
            if self.owner_ref != "controller:agent-final-message":
                raise VerifierTruthContractError(
                    "agent_final_message owner must be controller-owned"
                )
            if self.value_schema != "scalar.text" or self.objective_eligible:
                raise VerifierTruthContractError(
                    "agent_final_message must be non-objective scalar.text"
                )
            return
        if kind == "world_clock":
            _exact_object(self.source, {"kind", "field"}, label=self.truth_ref)
            _canonical_string(self.source["field"], label=f"{self.truth_ref}.field")
            if self.source["field"] != "elapsed_sec":
                raise VerifierTruthContractError(
                    "world_clock currently exposes only elapsed_sec"
                )
            if self.value_schema != "scalar.integer":
                raise VerifierTruthContractError(
                    "world_clock elapsed_sec must be scalar.integer"
                )
            return
        _exact_object(self.source, {"kind", "view"}, label=self.truth_ref)
        _canonical_string(self.source["view"], label=f"{self.truth_ref}.view")
        allowed_views = _LEDGER_VIEWS[kind]
        if self.source["view"] not in allowed_views:
            raise VerifierTruthContractError(
                f"{kind} view {self.source['view']!r} is not registered"
            )
        expected_schema = allowed_views[self.source["view"]]
        if self.value_schema != expected_schema:
            raise VerifierTruthContractError(
                f"{kind}.{self.source['view']} produces {expected_schema}, "
                f"not {self.value_schema}"
            )

    def _validate_predicate(self, reducer: str) -> None:
        predicate = self.source["predicate"]
        if predicate is None:
            if reducer in {"minimum", "maximum", "sum"}:
                raise VerifierTruthContractError(
                    f"reducer {reducer!r} requires a predicate naming its field"
                )
            return
        fields = {"field", "equals"}
        if reducer in {"minimum", "maximum", "sum"}:
            fields = {"field", "equals", "value_field"}
        predicate = _exact_object(
            predicate, fields, label=f"{self.truth_ref}.predicate"
        )
        _canonical_string(predicate["field"], label=f"{self.truth_ref}.predicate.field")
        _canonical_string(
            predicate["equals"], label=f"{self.truth_ref}.predicate.equals"
        )
        if "value_field" in predicate:
            _canonical_string(
                predicate["value_field"],
                label=f"{self.truth_ref}.predicate.value_field",
            )


@dataclass(frozen=True)
class VerifierTruthCatalog:
    truths: tuple[VerifierTruthDefinition, ...]
    evidence_refs: tuple[str, ...]

    @property
    def truth_by_ref(self) -> dict[str, VerifierTruthDefinition]:
        return {row.truth_ref: row for row in self.truths}

    def require_truth(self, truth_ref: str) -> VerifierTruthDefinition:
        try:
            return self.truth_by_ref[truth_ref]
        except KeyError as exc:
            raise VerifierTruthContractError(
                f"unregistered verifier truth reference: {truth_ref!r}"
            ) from exc

    def require_evidence(self, evidence_ref: str) -> None:
        if evidence_ref not in self.evidence_refs:
            raise VerifierTruthContractError(
                f"unregistered C-09 evidence reference: {evidence_ref!r}"
            )


def _discover_catalog_path() -> Path:
    """Find the canonical catalog corpus without encoding a repository layout."""

    roots = []
    try:
        # The World Engine ships the contracts next to its ``lifeworld`` package.
        import lifeworld

        roots.append(Path(lifeworld.__file__).resolve().parents[1])
    except ImportError:
        pass
    here = Path(__file__).resolve()
    for parent in here.parents:
        roots.extend((parent, parent / "engine"))
    for root in roots:
        candidate = root / _CATALOG_RELATIVE
        if candidate.is_file():
            return candidate
    raise VerifierTruthContractError("verifier truth catalog corpus is missing")


def _load_catalog(path: Path) -> VerifierTruthCatalog:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise VerifierTruthContractError(
            f"verifier truth catalog cannot be read: {exc}"
        ) from exc
    root = _exact_object(
        raw,
        {"schema_id", "truths", "evidence_refs"},
        label="verifier truth catalog",
    )
    if root["schema_id"] != VERIFIER_TRUTH_CATALOG_SCHEMA_ID:
        raise VerifierTruthContractError("verifier truth catalog schema_id is invalid")
    if type(root["truths"]) is not list or not root["truths"]:
        raise VerifierTruthContractError("truths must be a non-empty exact list")
    truths: list[VerifierTruthDefinition] = []
    for index, row in enumerate(root["truths"]):
        item = _exact_object(
            row,
            {"truth_ref", "owner_ref", "value_schema", "objective_eligible", "source"},
            label=f"truths[{index}]",
        )
        truths.append(
            VerifierTruthDefinition(
                truth_ref=_canonical_string(item["truth_ref"], label="truth_ref"),
                owner_ref=_canonical_string(item["owner_ref"], label="owner_ref"),
                value_schema=_canonical_string(
                    item["value_schema"], label="value_schema"
                ),
                objective_eligible=item["objective_eligible"],
                source=deepcopy(item["source"]),
            )
        )
    refs = [row.truth_ref for row in truths]
    if refs != sorted(set(refs)):
        raise VerifierTruthContractError(
            "truths must be unique and canonically ordered"
        )

    evidence_refs = root["evidence_refs"]
    if type(evidence_refs) is not list or any(
        type(row) is not str for row in evidence_refs
    ):
        raise VerifierTruthContractError("evidence_refs must be an exact string list")
    if evidence_refs != sorted(set(evidence_refs)):
        raise VerifierTruthContractError(
            "evidence_refs must be unique and canonically ordered"
        )
    return VerifierTruthCatalog(tuple(truths), tuple(evidence_refs))


def current_verifier_truth_catalog() -> VerifierTruthCatalog:
    """Load the one current World-owned catalog, failing closed on any drift."""

    return _load_catalog(_discover_catalog_path())
