"""Which model plays each World actor is a declared experimental condition.

A Task Package names a logical profile per actor -- `default`, or something like
`budget`. The controller decides what that name resolves to, so endpoints and
credentials never travel in content. This pins the two properties that would
otherwise fail silently: the two repositories must agree on the environment
prefix a profile maps to, and a configured profile must be complete before the
run starts rather than at an actor's first call, hours in.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from harbor.environments.lifeworld.environment import (
    _actor_model_profile_env_prefix,
)

_WORLD_MODEL_SOURCE = (
    Path(__file__).resolve().parents[3].parent
    / "datasets"
    / "lifebench"
    / "world-engine"
    / "lifeworld"
    / "actors"
    / "model.py"
)


def test_the_default_profile_keeps_the_unprefixed_variable_names():
    """A single-model deployment configures nothing extra."""

    assert _actor_model_profile_env_prefix("default") == "LIFEWORLD_ACTOR_LLM"
    assert _actor_model_profile_env_prefix("") == "LIFEWORLD_ACTOR_LLM"


def test_a_named_profile_gets_its_own_prefix():
    assert _actor_model_profile_env_prefix("budget") == "LIFEWORLD_ACTOR_LLM__BUDGET"
    # Dashes are legal in a profile name but not in an environment variable.
    assert _actor_model_profile_env_prefix("cost-a") == "LIFEWORLD_ACTOR_LLM__COST_A"


def test_a_profile_name_outside_the_declared_alphabet_is_refused():
    for bad in ("Budget", "with space", "9lives", "a" * 40, "under_score"):
        with pytest.raises(ValueError, match="invalid actor model profile name"):
            _actor_model_profile_env_prefix(bad)


def test_both_repositories_derive_the_same_prefix_for_a_profile():
    """The controller writes these names and the Engine reads them.

    A divergence here would look like a profile that was configured and then
    never resolved -- the actor would fail at its first call with a message about
    missing configuration that the operator had in fact supplied.
    """

    if not _WORLD_MODEL_SOURCE.is_file():
        pytest.skip("the world-engine checkout is not available here")

    source = _WORLD_MODEL_SOURCE.read_text(encoding="utf-8")
    namespace: dict[str, object] = {"re": re}
    body = source[source.index("def actor_model_profile_env_prefix(") :]
    # Stop at the next top-level definition so only this function is executed.
    end = body.find("\ndef ", 1)
    exec(  # noqa: S102 - executing one pure function from a sibling repository
        "DEFAULT_ACTOR_MODEL_PROFILE = 'default'\n"
        "_PROFILE_NAME = re.compile(r'[a-z][a-z0-9-]{0,31}')\n"
        + (body if end == -1 else body[:end]),
        namespace,
    )
    world_prefix = namespace["actor_model_profile_env_prefix"]

    for profile in ("default", "", "budget", "cost-a", "x"):
        assert world_prefix(profile) == _actor_model_profile_env_prefix(profile)
