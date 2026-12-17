"""Task-package timezone boundaries require explicit absolute timestamps."""

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.clock import WorldClock
from lifeworld.core.world import World
from lifeworld.domain.authority import AuthoritySystem
from lifeworld.domain.catalog import CatalogSystem
from lifeworld.domain.documents import DocumentSystem
from lifeworld.domain.identity import IdentitySystem
from lifeworld.domain.policy import PolicySystem
from lifeworld.task_package import build_task_world, compile_task_package


ROOT = Path(__file__).resolve().parents[1]


def test_clock_preserves_explicit_timezone_for_epoch_and_moment():
    clock = WorldClock(
        epoch=datetime.fromisoformat("2026-09-01T08:30:00+08:00"),
        timezone_name="Asia/Shanghai",
    )

    assert clock.epoch.isoformat() == "2026-09-01T08:30:00+08:00"
    assert clock.sec_of("2026-09-01T08:31:00+08:00") == 60


def test_policy_registration_rejects_naive_absolute_bounds():
    world = World(epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"))
    policy = world.register_system(PolicySystem(world.ctx))

    with pytest.raises(ValueError, match="timezone-aware"):
        policy.add(
            "policy:test",
            "Test",
            "test",
            effective_from="2026-09-01T00:00:00",
        )


def test_identity_credential_rejects_naive_absolute_bounds():
    world = World(epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"))
    identity = world.register_system(IdentitySystem(world.ctx))
    identity.add_subject("person:test", "Test User")

    with pytest.raises(ValueError, match="timezone-aware"):
        identity.issue_credential(
            "credential:test",
            "person:test",
            "identity",
            valid_from="2026-09-01T00:00:00",
        )


@pytest.mark.parametrize(
    ("system_type", "write"),
    (
        (
            DocumentSystem,
            lambda system: system.add(
                "DOC-TEST",
                "person:test",
                "Test",
                "test",
                issued_at="2026-09-01T00:00:00",
            ),
        ),
        (
            AuthoritySystem,
            lambda system: system.grant(
                "grant:test",
                "person:test",
                "delegate:test",
                "test",
                expires_at="2026-09-01T00:00:00",
            ),
        ),
        (
            CatalogSystem,
            lambda system: system.add(
                "offer:test",
                "provider:test",
                "Test",
                "test",
                valid_from="2026-09-01T00:00:00",
            ),
        ),
    ),
)
def test_domain_validity_windows_reject_naive_timestamps(system_type, write):
    world = World(epoch=datetime.fromisoformat("2026-09-01T00:00:00+08:00"))
    system = world.register_system(system_type(world.ctx))

    with pytest.raises(ValueError, match="timezone-aware"):
        write(system)
