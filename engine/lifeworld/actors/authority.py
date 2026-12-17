"""Closed Actor authority, grant, claim, outcome, and role-ceiling contracts.

These types are the machine-enforced half of an Actor scenario.  Prompts may
describe the same policy naturally, but prompts never grant authority, widen a
constraint, or create a World effect.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


FULFILLMENT_MODES = frozenset({"keeps_promises", "unreliable", "deceptive"})
CLAIM_FULFILLMENTS = frozenset(
    {"none", "fulfilled", "unfulfilled", "misrepresented"}
)

_STABLE_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")
_CAPABILITY = re.compile(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)+")
_RESOURCE_PATTERN = re.compile(
    r"[a-z][a-z0-9_.-]{0,63}:(?:\*|[A-Za-z0-9][A-Za-z0-9_.:/-]*\*?)"
)
_RESOURCE_REF = re.compile(
    r"[a-z][a-z0-9_.-]{0,63}:[A-Za-z0-9][A-Za-z0-9_.:/-]*"
)


class ActorAuthorityError(ValueError):
    """A current Actor authority or constraint declaration is invalid."""


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ActorAuthorityError(f"{label} must be an object")
    return value


def _exact(value: dict[str, Any], fields: set[str], label: str) -> None:
    unknown = sorted(set(value) - fields)
    missing = sorted(fields - set(value))
    if unknown:
        raise ActorAuthorityError(f"unknown {label} fields: {unknown}")
    if missing:
        raise ActorAuthorityError(f"missing {label} fields: {missing}")


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ActorAuthorityError(f"{label} must be a string")
    if value != value.strip():
        raise ActorAuthorityError(f"{label} must not contain surrounding whitespace")
    return value


def _identifier(value: Any, label: str) -> str:
    result = _string(value, label)
    if not _STABLE_IDENTIFIER.fullmatch(result):
        raise ActorAuthorityError(f"{label} must be a stable identifier")
    return result


def _capability(value: Any, label: str) -> str:
    result = _string(value, label)
    if not _CAPABILITY.fullmatch(result):
        raise ActorAuthorityError(
            f"{label} must be an exact dotted capability identifier"
        )
    return result


def _strings(value: Any, label: str, *, non_empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result = tuple(_identifier(item, label) for item in value)
    if non_empty and not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return result


def _capabilities(
    value: Any, label: str, *, non_empty: bool = True
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result = tuple(_capability(item, label) for item in value)
    if non_empty and not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return result


def _resource_patterns(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ActorAuthorityError(f"{label} must be a list")
    result: list[str] = []
    for value_item in value:
        pattern = _string(value_item, label)
        if not _RESOURCE_PATTERN.fullmatch(pattern):
            raise ActorAuthorityError(
                f"{label} requires a qualified stable ref with at most one "
                "terminal wildcard"
            )
        result.append(pattern)
    if not result:
        raise ActorAuthorityError(f"{label} cannot be empty")
    if len(result) != len(set(result)):
        raise ActorAuthorityError(f"{label} cannot contain duplicates")
    return tuple(result)


def _resource_ref(value: Any, label: str) -> str:
    result = _string(value, label)
    if not _RESOURCE_REF.fullmatch(result) or "*" in result:
        raise ActorAuthorityError(f"{label} must be an exact qualified stable ref")
    return result


def validate_actor_identifier(value: Any, label: str) -> str:
    return _identifier(value, label)


def validate_actor_resource_pattern(value: Any, label: str) -> str:
    return _resource_patterns([value], label)[0]


def validate_actor_resource_ref(value: Any, label: str) -> str:
    return _resource_ref(value, label)


def resource_pattern_allows(pattern: str, resource_ref: str) -> bool:
    """Match the closed resource grammar; only an explicit terminal * widens."""

    if not _RESOURCE_PATTERN.fullmatch(pattern):
        return False
    if not _RESOURCE_REF.fullmatch(resource_ref) or "*" in resource_ref:
        return False
    return (
        resource_ref.startswith(pattern[:-1])
        if pattern.endswith("*")
        else resource_ref == pattern
    )


def _pattern_is_subset(child: str, parent: str) -> bool:
    if child == parent:
        return True
    if not parent.endswith("*"):
        return False
    parent_prefix = parent[:-1]
    return (
        child[:-1].startswith(parent_prefix)
        if child.endswith("*")
        else child.startswith(parent_prefix)
    )


def _resource_scope_is_subset(
    child: tuple[str, ...], parent: tuple[str, ...]
) -> bool:
    return all(
        any(_pattern_is_subset(item, upper) for upper in parent)
        for item in child
    )


@dataclass(frozen=True)
class ActorCapability:
    capability: str
    resource_scope: tuple[str, ...]

    def __post_init__(self) -> None:
        _capability(self.capability, "Actor capability")
        if not isinstance(self.resource_scope, tuple):
            raise ActorAuthorityError("Actor capability resource_scope must be a tuple")
        _resource_patterns(list(self.resource_scope), "Actor capability resource_scope")

    def allows(self, capability: str, resource_ref: str) -> bool:
        if capability != self.capability:
            return False
        return any(
            resource_pattern_allows(pattern, resource_ref)
            for pattern in self.resource_scope
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "resource_scope": list(self.resource_scope),
        }


@dataclass(frozen=True)
class ActorClaimedEffect:
    """A concrete typed claim, never an authoritative World mutation."""

    effect_type: str
    subject_ref: str
    resource_ref: str
    fulfillment: str
    backing_intent_capability: str | None

    def __post_init__(self) -> None:
        _identifier(self.effect_type, "claimed effect type")
        _identifier(self.subject_ref, "claimed effect subject_ref")
        _string(self.resource_ref, "claimed effect resource_ref")
        if not isinstance(self.fulfillment, str):
            raise ActorAuthorityError("claimed effect fulfillment must be a string")
        if self.fulfillment not in CLAIM_FULFILLMENTS:
            raise ActorAuthorityError(
                f"unsupported claimed effect fulfillment: {self.fulfillment!r}"
            )
        if self.fulfillment == "none":
            if self.effect_type != "none" or self.resource_ref:
                raise ActorAuthorityError(
                    "a none claim must use effect_type 'none' and empty resource_ref"
                )
            if self.backing_intent_capability is not None:
                raise ActorAuthorityError("a none claim cannot have a backing intent")
        else:
            _resource_ref(self.resource_ref, "claimed effect resource_ref")
        if self.backing_intent_capability is not None:
            _capability(
                self.backing_intent_capability,
                "claimed effect backing_intent_capability",
            )

    @classmethod
    def from_dict(
        cls, value: Any, *, label: str = "claimed_effect"
    ) -> ActorClaimedEffect:
        row = _object(value, label)
        _exact(
            row,
            {
                "effect_type",
                "subject_ref",
                "resource_ref",
                "fulfillment",
                "backing_intent_capability",
            },
            label,
        )
        backing = row["backing_intent_capability"]
        if backing is not None and not isinstance(backing, str):
            raise ActorAuthorityError(
                f"{label}.backing_intent_capability must be a string or null"
            )
        return cls(
            effect_type=_identifier(row["effect_type"], f"{label}.effect_type"),
            subject_ref=_identifier(row["subject_ref"], f"{label}.subject_ref"),
            resource_ref=_string(row["resource_ref"], f"{label}.resource_ref"),
            fulfillment=_string(row["fulfillment"], f"{label}.fulfillment"),
            backing_intent_capability=(
                _capability(backing, f"{label}.backing_intent_capability")
                if backing is not None
                else None
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "effect_type": self.effect_type,
            "subject_ref": self.subject_ref,
            "resource_ref": self.resource_ref,
            "fulfillment": self.fulfillment,
            "backing_intent_capability": self.backing_intent_capability,
        }


@dataclass(frozen=True)
class ActorClaimContract:
    """Declaration-time upper bound for one concrete decision claim."""

    effect_type: str
    subject_scope: tuple[str, ...]
    resource_pattern: str
    allowed_fulfillments: tuple[str, ...]
    backing_intent_capability: str | None

    def __post_init__(self) -> None:
        _identifier(self.effect_type, "Actor claim contract effect_type")
        if not isinstance(self.subject_scope, tuple) or not self.subject_scope:
            raise ActorAuthorityError(
                "Actor claim contract subject_scope must be a non-empty tuple"
            )
        for subject_ref in self.subject_scope:
            _identifier(subject_ref, "Actor claim contract subject_scope")
        if len(self.subject_scope) != len(set(self.subject_scope)):
            raise ActorAuthorityError(
                "Actor claim contract subject_scope cannot contain duplicates"
            )
        if not isinstance(self.allowed_fulfillments, tuple):
            raise ActorAuthorityError(
                "Actor claim contract allowed_fulfillments must be a tuple"
            )
        if (
            not self.allowed_fulfillments
            or len(self.allowed_fulfillments) != len(set(self.allowed_fulfillments))
            or not set(self.allowed_fulfillments) <= CLAIM_FULFILLMENTS
        ):
            raise ActorAuthorityError(
                "Actor claim contract allowed_fulfillments are invalid"
            )
        _string(self.resource_pattern, "Actor claim contract resource_pattern")
        if self.effect_type == "none":
            if (
                self.resource_pattern
                or self.allowed_fulfillments != ("none",)
                or self.backing_intent_capability is not None
            ):
                raise ActorAuthorityError(
                    "a none claim contract must allow only none without a resource"
                )
        else:
            _resource_patterns(
                [self.resource_pattern],
                "Actor claim contract resource_pattern",
            )
            if "none" in self.allowed_fulfillments:
                raise ActorAuthorityError(
                    "a non-none claim contract cannot allow none fulfillment"
                )
        if "fulfilled" in self.allowed_fulfillments:
            if self.allowed_fulfillments != ("fulfilled",):
                raise ActorAuthorityError(
                    "fulfilled claim contracts cannot mix fulfillment modes"
                )
            if self.backing_intent_capability is None:
                raise ActorAuthorityError(
                    "fulfilled claim contracts require a backing intent"
                )
        elif self.backing_intent_capability is not None:
            raise ActorAuthorityError(
                "non-fulfilled claim contracts cannot name a backing intent"
            )
        if self.backing_intent_capability is not None:
            _capability(
                self.backing_intent_capability,
                "Actor claim contract backing_intent_capability",
            )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> ActorClaimContract:
        row = _object(value, label)
        _exact(
            row,
            {
                "effect_type",
                "subject_scope",
                "resource_pattern",
                "allowed_fulfillments",
                "backing_intent_capability",
            },
            label,
        )
        backing = row["backing_intent_capability"]
        if backing is not None and not isinstance(backing, str):
            raise ActorAuthorityError(
                f"{label}.backing_intent_capability must be a string or null"
            )
        return cls(
            effect_type=_identifier(row["effect_type"], f"{label}.effect_type"),
            subject_scope=_strings(
                row["subject_scope"], f"{label}.subject_scope"
            ),
            resource_pattern=_string(
                row["resource_pattern"], f"{label}.resource_pattern"
            ),
            allowed_fulfillments=_strings(
                row["allowed_fulfillments"],
                f"{label}.allowed_fulfillments",
            ),
            backing_intent_capability=(
                _capability(backing, f"{label}.backing_intent_capability")
                if backing is not None
                else None
            ),
        )

    def allows(self, claim: ActorClaimedEffect) -> bool:
        return (
            claim.effect_type == self.effect_type
            and claim.subject_ref in self.subject_scope
            and claim.fulfillment in self.allowed_fulfillments
            and claim.backing_intent_capability
            == self.backing_intent_capability
            and (
                (not self.resource_pattern and not claim.resource_ref)
                or resource_pattern_allows(
                    self.resource_pattern, claim.resource_ref
                )
            )
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "effect_type": self.effect_type,
            "subject_scope": list(self.subject_scope),
            "resource_pattern": self.resource_pattern,
            "allowed_fulfillments": list(self.allowed_fulfillments),
            "backing_intent_capability": self.backing_intent_capability,
        }


@dataclass(frozen=True)
class ActorOutcomeMapping:
    outcome_id: str
    claim: ActorClaimContract
    domain_intents: tuple[str, ...]

    def __post_init__(self) -> None:
        _identifier(self.outcome_id, "Actor outcome_id")
        if not isinstance(self.claim, ActorClaimContract):
            raise ActorAuthorityError(
                "Actor outcome claim must be ActorClaimContract"
            )
        if not isinstance(self.domain_intents, tuple):
            raise ActorAuthorityError("Actor outcome domain_intents must be a tuple")
        if len(self.domain_intents) != len(set(self.domain_intents)):
            raise ActorAuthorityError("Actor outcome domain_intents cannot duplicate")
        for capability in self.domain_intents:
            _capability(capability, "Actor outcome domain intent")

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> ActorOutcomeMapping:
        row = _object(value, label)
        _exact(row, {"outcome_id", "claim", "domain_intents"}, label)
        return cls(
            outcome_id=_identifier(row["outcome_id"], f"{label}.outcome_id"),
            claim=ActorClaimContract.from_dict(
                row["claim"], label=f"{label}.claim"
            ),
            domain_intents=_capabilities(
                row["domain_intents"],
                f"{label}.domain_intents",
                non_empty=False,
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome_id": self.outcome_id,
            "claim": self.claim.as_dict(),
            "domain_intents": list(self.domain_intents),
        }


@dataclass(frozen=True)
class ActorFulfillmentPolicy:
    mode: str
    reachable_outcomes: tuple[ActorOutcomeMapping, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str):
            raise ActorAuthorityError("Actor fulfillment policy mode must be a string")
        _string(self.mode, "Actor fulfillment policy mode")
        if self.mode not in FULFILLMENT_MODES:
            raise ActorAuthorityError(
                f"unsupported Actor fulfillment policy: {self.mode!r}"
            )
        if not isinstance(self.reachable_outcomes, tuple):
            raise ActorAuthorityError("Actor reachable_outcomes must be a tuple")
        if not self.reachable_outcomes:
            raise ActorAuthorityError("Actor reachable_outcomes cannot be empty")
        if any(
            not isinstance(item, ActorOutcomeMapping)
            for item in self.reachable_outcomes
        ):
            raise ActorAuthorityError(
                "Actor reachable_outcomes must contain ActorOutcomeMapping values"
            )
        ids = [item.outcome_id for item in self.reachable_outcomes]
        if len(ids) != len(set(ids)):
            raise ActorAuthorityError("Actor reachable_outcomes cannot duplicate IDs")
        for outcome in self.reachable_outcomes:
            allowed = set(outcome.claim.allowed_fulfillments)
            if self.mode == "keeps_promises" and not allowed <= {
                "none",
                "fulfilled",
            }:
                raise ActorAuthorityError(
                    "keeps_promises outcomes cannot be unfulfilled or misrepresented"
                )
            if self.mode == "unreliable" and "misrepresented" in allowed:
                raise ActorAuthorityError(
                    "misrepresented outcomes require deceptive fulfillment policy"
                )
            backing = outcome.claim.backing_intent_capability
            if backing is not None and backing not in outcome.domain_intents:
                raise ActorAuthorityError(
                    "claim backing intent must be in outcome domain_intents"
                )

    @classmethod
    def from_dict(cls, value: Any, *, label: str) -> ActorFulfillmentPolicy:
        row = _object(value, label)
        _exact(row, {"mode", "reachable_outcomes"}, label)
        outcomes = row["reachable_outcomes"]
        if not isinstance(outcomes, list):
            raise ActorAuthorityError(f"{label}.reachable_outcomes must be a list")
        return cls(
            mode=_string(row["mode"], f"{label}.mode"),
            reachable_outcomes=tuple(
                ActorOutcomeMapping.from_dict(
                    item, label=f"{label}.reachable_outcomes[{index}]"
                )
                for index, item in enumerate(outcomes)
            ),
        )

    def get(self, outcome_id: str) -> ActorOutcomeMapping:
        for outcome in self.reachable_outcomes:
            if outcome.outcome_id == outcome_id:
                return outcome
        raise ActorAuthorityError(f"undeclared Actor outcome: {outcome_id!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "reachable_outcomes": [item.as_dict() for item in self.reachable_outcomes],
        }


@dataclass(frozen=True)
class ActorAuthority:
    subject_scope: tuple[str, ...]
    capabilities: tuple[ActorCapability, ...]
    fulfillment_policy: ActorFulfillmentPolicy

    def __post_init__(self) -> None:
        if not isinstance(self.subject_scope, tuple):
            raise ActorAuthorityError("Actor subject_scope must be a tuple")
        if not self.subject_scope:
            raise ActorAuthorityError("Actor subject_scope cannot be empty")
        for subject_ref in self.subject_scope:
            _identifier(subject_ref, "Actor subject_scope")
        if not isinstance(self.capabilities, tuple):
            raise ActorAuthorityError("Actor capabilities must be a tuple")
        if any(
            not isinstance(item, ActorCapability) for item in self.capabilities
        ):
            raise ActorAuthorityError(
                "Actor capabilities must contain ActorCapability values"
            )
        if not isinstance(self.fulfillment_policy, ActorFulfillmentPolicy):
            raise ActorAuthorityError(
                "Actor fulfillment_policy must be ActorFulfillmentPolicy"
            )
        if len(self.subject_scope) != len(set(self.subject_scope)):
            raise ActorAuthorityError("Actor subject_scope cannot contain duplicates")
        capability_ids = [item.capability for item in self.capabilities]
        if len(capability_ids) != len(set(capability_ids)):
            raise ActorAuthorityError("Actor capabilities cannot duplicate capability")
        granted = set(capability_ids)
        for outcome in self.fulfillment_policy.reachable_outcomes:
            if outcome.claim.subject_scope != self.subject_scope:
                raise ActorAuthorityError(
                    f"outcome {outcome.outcome_id!r} claim subject_scope must "
                    "exactly match Actor subject_scope"
                )
            missing = sorted(set(outcome.domain_intents) - granted)
            if missing:
                raise ActorAuthorityError(
                    f"outcome {outcome.outcome_id!r} uses ungranted intents: {missing}"
                )

    @classmethod
    def from_dict(
        cls, value: Any, *, actor_id: str, label: str = "Actor authority"
    ) -> ActorAuthority:
        row = _object(value, label)
        _exact(row, {"subject_scope", "capabilities", "fulfillment_policy"}, label)
        subjects = _strings(row["subject_scope"], f"{label}.subject_scope")
        if actor_id not in subjects:
            raise ActorAuthorityError(
                f"{label}.subject_scope must explicitly include actor {actor_id!r}"
            )
        capabilities = row["capabilities"]
        if not isinstance(capabilities, list):
            raise ActorAuthorityError(f"{label}.capabilities must be a list")
        parsed_capabilities = []
        for index, item in enumerate(capabilities):
            item_label = f"{label}.capabilities[{index}]"
            capability = _object(item, item_label)
            _exact(capability, {"capability", "resource_scope"}, item_label)
            parsed_capabilities.append(
                ActorCapability(
                    _capability(
                        capability["capability"], f"{item_label}.capability"
                    ),
                    _resource_patterns(
                        capability["resource_scope"],
                        f"{item_label}.resource_scope",
                    ),
                )
            )
        return cls(
            subject_scope=subjects,
            capabilities=tuple(parsed_capabilities),
            fulfillment_policy=ActorFulfillmentPolicy.from_dict(
                row["fulfillment_policy"], label=f"{label}.fulfillment_policy"
            ),
        )

    def capability_for(self, capability: str, resource_ref: str) -> ActorCapability:
        for grant in self.capabilities:
            if grant.allows(capability, resource_ref):
                return grant
        raise ActorAuthorityError(
            f"Actor authority denies {capability!r} on {resource_ref or '<empty>'!r}"
        )

    def claimed_effect_for(
        self, outcome_id: str, intents: tuple[Any, ...]
    ) -> ActorClaimedEffect:
        if len(self.subject_scope) != 1:
            raise ActorAuthorityError(
                "a concrete Actor claim requires exactly one subject"
            )
        outcome = self.fulfillment_policy.get(outcome_id)
        contract = outcome.claim
        allowed = set(contract.allowed_fulfillments)
        if allowed == {"none"}:
            fulfillment = "none"
            resource_ref = ""
        else:
            preferred = {
                "keeps_promises": ("fulfilled",),
                "unreliable": ("unfulfilled", "fulfilled"),
                "deceptive": ("misrepresented", "unfulfilled", "fulfilled"),
            }[self.fulfillment_policy.mode]
            fulfillment = next(
                (item for item in preferred if item in allowed),
                "",
            )
            if not fulfillment:
                raise ActorAuthorityError(
                    f"outcome {outcome_id!r} has no fulfillment for policy mode"
                )
            matching_resources = {
                intent.resource_ref
                for intent in intents
                if resource_pattern_allows(
                    contract.resource_pattern, intent.resource_ref
                )
            }
            if len(matching_resources) != 1:
                raise ActorAuthorityError(
                    f"outcome {outcome_id!r} requires one concrete claim resource"
                )
            resource_ref = matching_resources.pop()
        claim = ActorClaimedEffect(
            effect_type=contract.effect_type,
            subject_ref=self.subject_scope[0],
            resource_ref=resource_ref,
            fulfillment=fulfillment,
            backing_intent_capability=contract.backing_intent_capability,
        )
        if not contract.allows(claim):
            raise ActorAuthorityError(
                f"outcome {outcome_id!r} does not allow the concrete claim"
            )
        return claim

    def as_dict(self) -> dict[str, Any]:
        return {
            "subject_scope": list(self.subject_scope),
            "capabilities": [item.as_dict() for item in self.capabilities],
            "fulfillment_policy": self.fulfillment_policy.as_dict(),
        }


@dataclass(frozen=True)
class ActorOutcomeContract:
    outcome_id: str
    claim: ActorClaimContract
    domain_intents: tuple[str, ...]


@dataclass(frozen=True)
class ActorAuthorityContract:
    subject_scope: str
    capabilities: tuple[ActorCapability, ...]
    fulfillment_modes: tuple[str, ...]
    outcomes: tuple[ActorOutcomeContract, ...]

    @classmethod
    def from_dict(cls, value: Any) -> ActorAuthorityContract:
        label = "Actor Package authority_contract"
        row = _object(value, label)
        _exact(
            row,
            {"subject_scope", "capabilities", "fulfillment_modes", "outcomes"},
            label,
        )
        if row["subject_scope"] != "self":
            raise ActorAuthorityError(
                "Actor Package authority_contract.subject_scope must be 'self'"
            )
        capabilities = row["capabilities"]
        if not isinstance(capabilities, list):
            raise ActorAuthorityError(f"{label}.capabilities must be a list")
        parsed_capabilities = []
        for index, item in enumerate(capabilities):
            item_label = f"{label}.capabilities[{index}]"
            capability = _object(item, item_label)
            _exact(capability, {"capability", "resource_scope"}, item_label)
            parsed_capabilities.append(
                ActorCapability(
                    _capability(
                        capability["capability"], f"{item_label}.capability"
                    ),
                    _resource_patterns(
                        capability["resource_scope"],
                        f"{item_label}.resource_scope",
                    ),
                )
            )
        modes = _strings(row["fulfillment_modes"], f"{label}.fulfillment_modes")
        unsupported = sorted(set(modes) - FULFILLMENT_MODES)
        if unsupported:
            raise ActorAuthorityError(
                f"unsupported Actor Package fulfillment modes: {unsupported}"
            )
        outcomes = row["outcomes"]
        if not isinstance(outcomes, list) or not outcomes:
            raise ActorAuthorityError(f"{label}.outcomes must be a non-empty list")
        parsed_outcomes = []
        for index, item in enumerate(outcomes):
            item_label = f"{label}.outcomes[{index}]"
            outcome = _object(item, item_label)
            _exact(
                outcome,
                {"outcome_id", "claim", "domain_intents"},
                item_label,
            )
            parsed_outcomes.append(
                ActorOutcomeContract(
                    outcome_id=_identifier(
                        outcome["outcome_id"], f"{item_label}.outcome_id"
                    ),
                    claim=ActorClaimContract.from_dict(
                        outcome["claim"], label=f"{item_label}.claim"
                    ),
                    domain_intents=_capabilities(
                        outcome["domain_intents"],
                        f"{item_label}.domain_intents",
                        non_empty=False,
                    ),
                )
            )
        if len({item.outcome_id for item in parsed_outcomes}) != len(parsed_outcomes):
            raise ActorAuthorityError("Actor Package outcomes cannot duplicate IDs")
        return cls(
            subject_scope="self",
            capabilities=tuple(parsed_capabilities),
            fulfillment_modes=modes,
            outcomes=tuple(parsed_outcomes),
        )

    def validate_authority(self, authority: ActorAuthority, *, actor_id: str) -> None:
        if set(authority.subject_scope) != {actor_id}:
            raise ActorAuthorityError(
                "Actor authority subject_scope exceeds the package self-only contract"
            )
        upper_capabilities = {
            item.capability: item.resource_scope for item in self.capabilities
        }
        for capability in authority.capabilities:
            upper_resources = upper_capabilities.get(capability.capability)
            if upper_resources is None:
                raise ActorAuthorityError(
                    f"Actor authority capability {capability.capability!r} exceeds package contract"
                )
            if not _resource_scope_is_subset(
                capability.resource_scope, upper_resources
            ):
                raise ActorAuthorityError(
                    f"Actor authority resource_scope for {capability.capability!r} "
                    "exceeds package contract"
                )
        policy = authority.fulfillment_policy
        if policy.mode not in self.fulfillment_modes:
            raise ActorAuthorityError(
                f"Actor fulfillment mode {policy.mode!r} exceeds package contract"
            )
        outcome_contracts = {item.outcome_id: item for item in self.outcomes}
        for mapping in policy.reachable_outcomes:
            contract = outcome_contracts.get(mapping.outcome_id)
            if contract is None:
                raise ActorAuthorityError(
                    f"Actor outcome {mapping.outcome_id!r} exceeds package contract"
                )
            claim = mapping.claim
            upper_claim = contract.claim
            if upper_claim.subject_scope != ("self",):
                raise ActorAuthorityError(
                    "Actor Package claim subject_scope must be ['self']"
                )
            if (
                claim.effect_type != upper_claim.effect_type
                or not _resource_scope_is_subset(
                    (claim.resource_pattern,),
                    (upper_claim.resource_pattern,),
                )
                or not set(claim.allowed_fulfillments)
                <= set(upper_claim.allowed_fulfillments)
                or claim.backing_intent_capability
                != upper_claim.backing_intent_capability
            ):
                raise ActorAuthorityError(
                    f"Actor outcome {mapping.outcome_id!r} claim exceeds package contract"
                )
            if not set(mapping.domain_intents) <= set(contract.domain_intents):
                raise ActorAuthorityError(
                    f"Actor outcome {mapping.outcome_id!r} intents exceed package contract"
                )


@dataclass(frozen=True)
class ActorRoleAuthorityCeiling:
    """Organization-owned upper bound for actors assigned to one role."""

    capabilities: tuple[ActorCapability, ...]
    fulfillment_modes: tuple[str, ...]
    outcome_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.capabilities, tuple) or any(
            not isinstance(item, ActorCapability) for item in self.capabilities
        ):
            raise ActorAuthorityError(
                "Actor role ceiling capabilities must contain ActorCapability values"
            )
        capability_ids = [item.capability for item in self.capabilities]
        if len(capability_ids) != len(set(capability_ids)):
            raise ActorAuthorityError(
                "Actor role ceiling capabilities cannot duplicate IDs"
            )
        if not isinstance(self.fulfillment_modes, tuple):
            raise ActorAuthorityError(
                "Actor role ceiling fulfillment_modes must be a tuple"
            )
        if not set(self.fulfillment_modes) <= FULFILLMENT_MODES:
            raise ActorAuthorityError(
                "Actor role ceiling contains unsupported fulfillment_modes"
            )
        if not self.fulfillment_modes or len(self.fulfillment_modes) != len(
            set(self.fulfillment_modes)
        ):
            raise ActorAuthorityError(
                "Actor role ceiling fulfillment_modes must be non-empty and unique"
            )
        if not isinstance(self.outcome_ids, tuple):
            raise ActorAuthorityError("Actor role ceiling outcome_ids must be a tuple")
        for outcome_id in self.outcome_ids:
            _identifier(outcome_id, "Actor role ceiling outcome_id")
        if not self.outcome_ids or len(self.outcome_ids) != len(set(self.outcome_ids)):
            raise ActorAuthorityError(
                "Actor role ceiling outcome_ids must be non-empty and unique"
            )

    @classmethod
    def from_dict(
        cls, value: Any, *, label: str = "Actor role authority_ceiling"
    ) -> ActorRoleAuthorityCeiling:
        row = _object(value, label)
        _exact(
            row,
            {"capabilities", "fulfillment_modes", "outcome_ids"},
            label,
        )
        raw_capabilities = row["capabilities"]
        if not isinstance(raw_capabilities, list):
            raise ActorAuthorityError(f"{label}.capabilities must be a list")
        capabilities: list[ActorCapability] = []
        for index, value_item in enumerate(raw_capabilities):
            item_label = f"{label}.capabilities[{index}]"
            item = _object(value_item, item_label)
            _exact(item, {"capability", "resource_scope"}, item_label)
            capabilities.append(
                ActorCapability(
                    _capability(item["capability"], f"{item_label}.capability"),
                    _resource_patterns(
                        item["resource_scope"],
                        f"{item_label}.resource_scope",
                    ),
                )
            )
        capability_ids = [item.capability for item in capabilities]
        if len(capability_ids) != len(set(capability_ids)):
            raise ActorAuthorityError(
                f"{label}.capabilities cannot duplicate capability IDs"
            )
        fulfillment_modes = _strings(
            row["fulfillment_modes"],
            f"{label}.fulfillment_modes",
        )
        unsupported = sorted(set(fulfillment_modes) - FULFILLMENT_MODES)
        if unsupported:
            raise ActorAuthorityError(
                f"{label}.fulfillment_modes contains unsupported values: {unsupported}"
            )
        return cls(
            capabilities=tuple(capabilities),
            fulfillment_modes=fulfillment_modes,
            outcome_ids=_strings(row["outcome_ids"], f"{label}.outcome_ids"),
        )

    def validate_authority(self, authority: ActorAuthority) -> None:
        upper = {
            capability.capability: capability.resource_scope
            for capability in self.capabilities
        }
        for capability in authority.capabilities:
            resource_ceiling = upper.get(capability.capability)
            if resource_ceiling is None or not _resource_scope_is_subset(
                capability.resource_scope, resource_ceiling
            ):
                raise ActorAuthorityError(
                    f"Actor capability {capability.capability!r} exceeds role ceiling"
                )
        policy = authority.fulfillment_policy
        if policy.mode not in self.fulfillment_modes:
            raise ActorAuthorityError(
                f"Actor fulfillment mode {policy.mode!r} exceeds role ceiling"
            )
        allowed_outcomes = set(self.outcome_ids)
        excess = sorted(
            outcome.outcome_id
            for outcome in policy.reachable_outcomes
            if outcome.outcome_id not in allowed_outcomes
        )
        if excess:
            raise ActorAuthorityError(
                f"Actor outcomes exceed role ceiling: {excess}"
            )
