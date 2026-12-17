"""Software acceptance travels through private bootstrap, before Agent setup."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment


@pytest.mark.parametrize("matches", [True, False])
@pytest.mark.parametrize("interfaces", [{"gui"}, {"gui", "cli"}])
async def test_software_is_privately_verified_and_never_executes_agent_tools(
    tmp_path, matches, interfaces
):
    requirements = [
        {
            "package_id": "blender",
            "release_id": "ubuntu22.04-3.0.1",
            "version": "3.0.1",
            "manifest_sha256": "a" * 64,
            "commands": {"blender": "/usr/bin/blender"},
        }
    ]
    verified = [
        {
            key: row[key]
            for key in ("package_id", "release_id", "version", "manifest_sha256")
        }
        for row in requirements
    ]
    report = {"verified": verified if matches else []}
    native = SimpleNamespace(
        configure_products=AsyncMock(
            return_value={"configured": True, "native_software": report}
        )
    )
    environment = SimpleNamespace(
        _native=native,
        _interfaces=interfaces,
        _gui_apps=[],
        _desktop_apps=[],
        _cli_apps=[],
        _native_software=requirements,
        exec=AsyncMock(),
        trial_paths=SimpleNamespace(trial_dir=tmp_path),
    )
    if matches:
        await LifeWorldCuaEnvironment._configure_native_products(environment)
        path = tmp_path / "native-software.json"
        assert json.loads(path.read_text()) == report
        assert path.stat().st_mode & 0o077 == 0
    else:
        with pytest.raises(RuntimeError, match="private acceptance differs"):
            await LifeWorldCuaEnvironment._configure_native_products(environment)
        assert not (tmp_path / "native-software.json").exists()
    assert (
        native.configure_products.call_args.args[0]["native_software"] == requirements
    )
    assert native.configure_products.call_args.args[0]["product_shell_access"] is False
    environment.exec.assert_not_called()


def test_guest_configure_domains_equal_carrier_tls_identities():
    """The guest rejects /bootstrap/configure unless its domains equal the
    product TLS identities the carrier declared (R197 setup failure)."""
    from harbor.environments.lifeworld.environment import (
        GUEST_MODEL_HOST,
        guest_product_domains,
    )

    env = SimpleNamespace(
        _desktop_apps=[SimpleNamespace(domain="mail.example.cn"),
                       SimpleNamespace(domain="docs.example.cn")]
    )
    domains = guest_product_domains(env)
    assert domains == ["mail.example.cn", "docs.example.cn", GUEST_MODEL_HOST]
    assert len(set(domains)) == len(domains)
