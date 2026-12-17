"""Product routing stays in a private resolver table, not /etc/hosts."""

import ipaddress
import sys
from types import SimpleNamespace

import pytest

from lifeworld.time_runtime import guest_setup


def test_product_domains_are_private_resolver_data(tmp_path, monkeypatch):
    product_hosts = tmp_path / "product-hosts"
    resolver_pid = tmp_path / "resolver.pid"
    application_table = tmp_path / "application-clients"
    system_hosts = tmp_path / "hosts"
    resolver_pid.write_text("71\n")
    system_hosts.write_text(
        "192.168.254.1 office.example.cn\n"
        "192.168.254.1 models.local\n"
    )
    signals = []
    monkeypatch.setattr(guest_setup, "PRODUCT_HOSTS", product_hosts)
    monkeypatch.setattr(guest_setup, "RESOLVER_PID", resolver_pid)
    monkeypatch.setattr(guest_setup, "RESOLVER_GID", 65534)
    monkeypatch.setattr(guest_setup, "APPLICATION_TABLE", application_table)
    monkeypatch.setattr(guest_setup, "SYSTEM_HOSTS", system_hosts)
    monkeypatch.setattr(guest_setup.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    named = []
    monkeypatch.setattr(guest_setup.subprocess, "run", lambda argv, **kw: named.append(argv))
    monkeypatch.setattr(guest_setup, "SYSTEM_HOSTNAME", tmp_path / "hostname")
    monkeypatch.setitem(
        sys.modules,
        "guest_software",
        SimpleNamespace(verify=lambda values: values),
    )

    assert guest_setup.configure(
        {
            "gateway": "192.168.254.1",
            "domains": ["office.example.cn", "bank.example.cn"],
            "cli_apps": {},
            "clients": [],
            "hostname": "alice-laptop",
        }
    ) == {"configured": True}

    assert product_hosts.read_text() == (
        "192.168.254.1 office.example.cn\n"
        "192.168.254.1 bank.example.cn\n"
    )
    assert product_hosts.stat().st_mode & 0o777 == 0o640
    assert product_hosts.stat().st_gid == 65534
    hosts = system_hosts.read_text()
    assert hosts == guest_setup.stock_hosts("alice-laptop")
    assert "127.0.1.1\talice-laptop\n" in hosts
    assert "192.168.254.1" not in hosts
    assert "models.local" not in system_hosts.read_text()
    assert signals == [(71, guest_setup.signal.SIGHUP)]
    assert (tmp_path / "hostname").read_text() == "alice-laptop\n"
    assert named == [["hostname", "alice-laptop"]]


def test_public_product_addresses_are_distinct_and_stable():
    from lifeworld.time_runtime import network

    domains = ["chenghelearn.cn", "office.example.cn", "assistant.home.arpa"] + [
        f"shop{i}.cn" for i in range(200)
    ]
    table = guest_setup.product_addresses(domains, "192.168.254.1")
    assert table == guest_setup.product_addresses(domains, "192.168.254.1")
    # LAN names stay on the router/gateway address.
    assert table["assistant.home.arpa"] == ["192.168.254.1"]
    public = [a for d, v in table.items() if d != "assistant.home.arpa" for a in v]
    assert len(public) == len(set(public))
    blocks = [ipaddress.ip_network(b) for b in network.PRODUCT_BLOCKS]
    assert blocks == list(guest_setup.PRODUCT_BLOCKS)
    for address in public:
        ip = ipaddress.ip_address(address)
        assert any(ip in block for block in blocks)
        assert int(ip) & 0xFF not in (0, 1, 255)
    assert all(1 <= len(v) <= 2 for v in table.values())
    # Different sites, different answers (getent hosts a b shows two IPs).
    assert set(table["chenghelearn.cn"]).isdisjoint(table["office.example.cn"])


def test_resolver_publishes_public_addresses_only_when_routed(tmp_path, monkeypatch):
    product_hosts = tmp_path / "product-hosts"
    resolver_pid = tmp_path / "resolver.pid"
    resolver_pid.write_text("71\n")
    monkeypatch.setattr(guest_setup, "PRODUCT_HOSTS", product_hosts)
    monkeypatch.setattr(guest_setup, "RESOLVER_PID", resolver_pid)
    monkeypatch.setattr(guest_setup, "RESOLVER_GID", 65534)
    monkeypatch.setattr(guest_setup, "APPLICATION_TABLE", tmp_path / "apps")
    monkeypatch.setattr(guest_setup, "SYSTEM_HOSTS", tmp_path / "hosts")
    monkeypatch.setattr(guest_setup, "SYSTEM_HOSTNAME", tmp_path / "hostname")
    monkeypatch.setattr(guest_setup.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(guest_setup.subprocess, "run", lambda argv, **kw: None)
    monkeypatch.setitem(
        sys.modules, "guest_software", SimpleNamespace(verify=lambda values: values)
    )
    params = {
        "gateway": "192.168.254.1",
        "domains": ["office.example.cn", "assistant.home.arpa"],
        "cli_apps": {},
        "clients": [],
        "hostname": "alice-laptop",
        "public_addresses": True,
    }
    guest_setup.configure(params)
    table = guest_setup.product_addresses(params["domains"], "192.168.254.1")
    assert product_hosts.read_text() == "".join(
        f"{a} {d}\n" for d, v in table.items() for a in v
    )
    assert "192.168.254.1 office.example.cn" not in product_hosts.read_text()
    assert "192.168.254.1 assistant.home.arpa\n" in product_hosts.read_text()
    with pytest.raises(ValueError, match="boolean"):
        guest_setup.configure({**params, "public_addresses": "yes"})


def test_namespace_dnats_only_product_web_ports_to_the_gateway():
    from lifeworld.time_runtime.network import GatewayPolicy, GatewayPort

    policy = GatewayPolicy(
        "192.168.254.0/30",
        (GatewayPort("tcp", 80), GatewayPort("tcp", 443), GatewayPort("tcp", 8000)),
    )
    nat = policy.product_rules()
    assert "type nat hook output priority -100" in nat
    assert "ip daddr { 104.24.0.0/16, 52.84.0.0/16, 151.101.0.0/16 } tcp dport { 80, 443 }" in nat
    assert "dnat to 192.168.254.1" in nat and "8000" not in nat
    # The filter is unchanged: only gateway destinations are ever accepted.
    assert "104.24" not in policy.rules() and "52.84" not in policy.rules() and "151.101" not in policy.rules()
    assert GatewayPolicy(
        "192.168.254.0/30", (GatewayPort("tcp", 8000),)
    ).product_rules() is None
