"""One-time product installation data accepted by the private boot channel."""

import hashlib
import ipaddress
import json
import os
import re
import signal
import subprocess
from pathlib import Path

DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\Z")
APP = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
PRODUCT_HOSTS = Path("/run/local-resolver.hosts")
RESOLVER_PID = Path("/run/local-resolver.pid")
RESOLVER_GID = 65534
APPLICATION_TABLE = Path("/etc/app-connector")
SYSTEM_HOSTS = Path("/etc/hosts")
SYSTEM_HOSTNAME = Path("/etc/hostname")
HOSTNAME = re.compile(r"[a-z][a-z0-9-]{1,30}[a-z0-9]\Z")
# v3.6 F-11: public product websites resolve to distinct, ordinary-looking
# cloud addresses instead of one private gateway IP. The trusted host's
# run-local network namespace DNATs exactly these blocks (TCP 80/443) to the
# product gateway, and the guest kernel classifies them as gateway traffic.
# Keep in sync with network.PRODUCT_BLOCKS and the controlled-gateway patch.
PRODUCT_BLOCKS = (
    ipaddress.IPv4Network("104.24.0.0/16"),
    ipaddress.IPv4Network("52.84.0.0/16"),
    ipaddress.IPv4Network("151.101.0.0/16"),
)
# Names under the home network suffix are LAN services (the model host) and
# stay on the gateway address, like a router-provided local name.
LAN_SUFFIX = ".home.arpa"


def stock_hosts(hostname):
    """The /etc/hosts an Ubuntu desktop installer writes (v3.6 F-11)."""
    return (
        "127.0.0.1\tlocalhost\n"
        f"127.0.1.1\t{hostname}\n\n"
        "# The following lines are desirable for IPv6 capable hosts\n"
        "::1     ip6-localhost ip6-loopback\n"
        "fe00::0 ip6-localnet\n"
        "ff00::0 ip6-mcastprefix\n"
        "ff02::1 ip6-allnodes\n"
        "ff02::2 ip6-allrouters\n"
    )


def product_addresses(domains, gateway):
    """Stable resolver answers: one or two distinct public addresses per site.

    Addresses derive only from the domain name, so a site keeps its address
    across Trials, and no two sites in one machine share an address.
    """
    used = set()
    table = {}
    for domain in domains:
        if domain == LAN_SUFFIX[1:] or domain.endswith(LAN_SUFFIX):
            table[domain] = [gateway]
            continue
        digest = hashlib.sha256(domain.encode("ascii")).digest()
        block = PRODUCT_BLOCKS[digest[0] % len(PRODUCT_BLOCKS)]
        # A site sits on one /24 of its provider block, like a load-balanced
        # front end; half of the sites publish a second address there.
        count = 1 + (digest[1] & 1)
        start = int.from_bytes(digest[2:4], "big")
        addresses = []
        # 37 is coprime with 65536: the walk visits every host of the block.
        for step in range(block.num_addresses):
            index = (start + 37 * step) % block.num_addresses
            if index % 256 in (0, 1, 255):
                continue
            address = str(block[index])
            if address not in used:
                used.add(address)
                addresses.append(address)
                if len(addresses) == count:
                    break
        table[domain] = addresses
    return table


def configure(params):
    if type(params) is not dict or set(params) - {
        "trusted_ca", "native_software", "hostname", "public_addresses"
    } != {
        "gateway",
        "domains",
        "cli_apps",
        "clients",
    }:
        raise ValueError("invalid product setup data")
    from guest_software import verify

    software = verify(params.get("native_software", []))
    gateway = str(ipaddress.IPv4Address(params["gateway"]))
    domains = params["domains"]
    if type(domains) is not list or len(set(domains)) != len(domains):
        raise ValueError("product domains must be unique")
    if any(
        type(domain) is not str
        or not DOMAIN.fullmatch(domain)
        or "." not in domain
        or ".." in domain
        for domain in domains
    ):
        raise ValueError("invalid product hostname")
    apps = params["cli_apps"]
    if type(apps) is not dict or any(
        type(app) is not str or not APP.fullmatch(app) or domain not in domains
        for app, domain in apps.items()
    ):
        raise ValueError("invalid CLI product catalogue")
    clients = params["clients"]
    if type(clients) is not list:
        raise ValueError("product clients must be explicit installations")
    # v3.6 F-11: the machine is named after its owner, like a personal laptop.
    hostname = params.get("hostname", "ubuntu")
    if type(hostname) is not str or not HOSTNAME.fullmatch(hostname):
        raise ValueError("invalid personal hostname")
    SYSTEM_HOSTNAME.write_text(hostname + "\n")
    subprocess.run(["hostname", hostname], check=True)
    # Existing native bundles predate the private resolver table and may have
    # persisted a generated hosts file inside the writable disk image. Replace
    # it on every bind so product names and the model alias never become
    # world-readable system facts.
    SYSTEM_HOSTS.write_text(stock_hosts(hostname))
    # Keep product routing out of the world-readable system hosts file. The
    # local resolver reads this root-only table and presents ordinary DNS
    # answers to the desktop, including after a resolver reload.
    public = params.get("public_addresses", False)
    if type(public) is not bool:
        raise ValueError("public product addresses must be a boolean")
    table = (
        product_addresses(domains, gateway)
        if public
        else {domain: [gateway] for domain in domains}
    )
    content = "".join(
        f"{address} {domain}\n"
        for domain, addresses in table.items()
        for address in addresses
    )
    descriptor = os.open(
        PRODUCT_HOSTS,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        # dnsmasq drops to the dnsmasq user (nogroup) after startup, while the
        # table remains unreadable to the agent account.
        os.fchmod(descriptor, 0o640)
        os.fchown(descriptor, 0, RESOLVER_GID)
        os.write(descriptor, content.encode("ascii"))
    finally:
        os.close(descriptor)
    # dnsmasq reloads only the published hosts file; no recursive upstream.
    resolver_pid = int(RESOLVER_PID.read_text())
    os.kill(resolver_pid, signal.SIGHUP)
    table = APPLICATION_TABLE
    table.mkdir(mode=0o755, exist_ok=True)
    (table / "hosts").write_text(
        "".join(f"{app} {domain}\n" for app, domain in apps.items())
    )
    if "trusted_ca" in params:
        certificate = params["trusted_ca"]
        if (type(certificate) is not str or len(certificate) > 16384
            or not certificate.startswith("-----BEGIN CERTIFICATE-----\n")
            or "PRIVATE KEY" in certificate):
            raise ValueError("invalid public product CA certificate")
        authority = Path("/usr/local/share/ca-certificates/products.crt")
        authority.write_text(certificate)
        # The image already contains the verified distribution trust store.
        # Updating one run-scoped CA does not require rebuilding every distro
        # certificate symlink (hundreds of shell processes under UML).
        hashed = subprocess.check_output(
            ["openssl", "x509", "-in", str(authority), "-hash", "-noout"],
            text=True,
        ).strip()
        if not re.fullmatch(r"[a-f0-9]{8}", hashed):
            raise ValueError("invalid product CA subject hash")
        with Path("/etc/ssl/certs/ca-certificates.crt").open("a") as stream:
            stream.write("\n" + certificate)
        suffix = 0
        while (Path("/etc/ssl/certs") / f"{hashed}.{suffix}").exists():
            suffix += 1
        (Path("/etc/ssl/certs") / f"{hashed}.{suffix}").symlink_to(authority)
        # Linux Chrome consults the persona's NSS trust database. The public CA
        # is installed before any browser starts, alongside system TLS trust.
        database = Path("/home/user/.pki/nssdb")
        database.mkdir(parents=True, exist_ok=True)
        if not (database / "cert9.db").exists():
            subprocess.run(["certutil", "-N", "--empty-password", "-d", "sql:" + str(database)], check=True)
        subprocess.run(["certutil", "-A", "-d", "sql:" + str(database), "-n", "Home Network Root CA", "-t", "C,,", "-i", str(authority)], check=True)
        for path in (database.parent, database, *database.iterdir()):
            os.chown(path, 1000, 1000)
    for client in clients:
        subprocess.run(
            [
                "/usr/bin/python3",
                "-I",
                "/usr/local/lib/product-clients/install_client.py",
            ],
            input=json.dumps(client).encode(),
            check=True,
            capture_output=True,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
        )
    result = {"configured": True}
    if "native_software" in params:
        result["native_software"] = software
    return result
