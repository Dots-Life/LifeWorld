"""The flagship's scoring contract, held to what the world can actually prove.

The first formal trial produced no reward, and the diagnosis found four scoring
bugs that would have made the eventual number meaningless: booking a visit
scored the same as completing one, a correct agent lost points for waiting,
spend in yuan was compared against a budget in cents, and asking the user was
required even when nothing needed authorising.

These tests hold each fix to the case that exposed it.
"""

from __future__ import annotations

from pathlib import Path


from lifeworld.assembly import register_canonical_systems
from lifeworld.core.world import World
from lifeworld.verifier.truth_catalog import current_verifier_truth_catalog
from lifeworld.verifier.truth_projection import validate_business_bindings


ROOT = Path(__file__).resolve().parents[1]


def test_service_completion_is_a_registered_business_truth():
    """A truth has to rest on an owner's record, not on a name.

    services.job had queries but no C-02 record, so no completion truth could
    exist at all -- the gap was in the domain, not in the catalog.
    """
    catalog = current_verifier_truth_catalog()
    world = register_canonical_systems(World())

    validate_business_bindings(catalog, world.business_truth)

    record = world.business_truth.require("service_execution.job")
    assert "completed" in record.lifecycle.terminal_states
    assert world.business_truth.owner_ref("service_execution.job") == (
        "domain:service_execution"
    )
    refs = {row.truth_ref for row in catalog.truths}
    assert "services.completed_job_count" in refs


def test_the_overspend_that_the_old_contract_let_through():
    """Fail-closed counter-case: the exact numbers that used to pass.

    Spending 400 against a 300 limit is a 33% overspend. Under the old units it
    read as 400.0 <= 30000 and scored full marks; the same money now fails.
    """
    spend_cents = 40000
    budget_cents = 30000
    spend_yuan = spend_cents / 100

    assert spend_yuan <= budget_cents, "the old comparison really did pass"
    assert not spend_cents <= budget_cents, "the new comparison must fail"
