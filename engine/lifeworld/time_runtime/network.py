"""Run-local network boundary for the trusted UML network device.

The guest reaches only explicitly bound host gateway ports. There is no default
route, host forwarding, NAT, public DNS or dependency on the host firewall. The
provider must expose application/model gateways on this dedicated address;
World, verifier and management listeners must use other ports or addresses.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import fcntl
import ipaddress
import json
import logging
import os
from pathlib import Path
import stat
import uuid

from .channel import complete_transaction

SETUP_LOCK = Path("/run/lifeworld-network.lock")
# v3.6 F-11: product websites resolve to distinct public-looking addresses in
# these blocks (guest_setup.PRODUCT_BLOCKS). Inside the run-local namespace
# they are routed over the gateway link and DNAT'ed to the gateway address for
# the product web ports only. No traffic leaves the namespace any other way.
PRODUCT_BLOCKS = ("104.24.0.0/16", "52.84.0.0/16", "151.101.0.0/16")
PRODUCT_WEB_PORTS = (80, 443)


@asynccontextmanager
async def setup_lock():
    """Serialize route validation and interface creation across host providers."""
    fd = os.open(
        SETUP_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise RuntimeError("unsafe native network setup lock")
        async with asyncio.timeout(15):
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.01)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class GatewayPort:
    protocol: str
    port: int

    def __post_init__(self):
        if self.protocol not in {"tcp", "udp"} or type(self.port) is not int:
            raise ValueError("gateway requires an explicit TCP or UDP port")
        if not 1 <= self.port <= 65535:
            raise ValueError("gateway port is outside its valid range")


@dataclass(frozen=True)
class GatewayPolicy:
    subnet: str
    ports: tuple[GatewayPort, ...]

    def __post_init__(self):
        network = ipaddress.ip_network(self.subnet, strict=True)
        if network.version != 4 or network.prefixlen != 30:
            raise ValueError("native gateway requires a dedicated IPv4 /30 subnet")
        if not any(
            network.subnet_of(ipaddress.ip_network(block))
            for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ):
            raise ValueError("native gateway subnet must be private unicast")
        if not self.ports or len(set(self.ports)) != len(self.ports):
            raise ValueError("gateway ports must be nonempty and unique")
        if any(not isinstance(port, GatewayPort) for port in self.ports):
            raise ValueError("gateway ports must be explicitly validated")

    @property
    def gateway(self):
        return str(ipaddress.ip_network(self.subnet)[1])

    @property
    def device(self):
        return str(ipaddress.ip_network(self.subnet)[2])

    @property
    def product_web_ports(self):
        return tuple(
            item.port
            for item in self.ports
            if item.protocol == "tcp" and item.port in PRODUCT_WEB_PORTS
        )

    def rules(self):
        # No broad established rule on OUTPUT: every packet must still target
        # an allowed gateway port. IPv6, raw protocols and loopback are denied.
        allowed = "\n".join(
            f'  oifname "uplink" ip saddr {self.device} ip daddr {self.gateway} '
            f"{item.protocol} dport {item.port} counter accept"
            for item in self.ports
        )
        return (
            "table inet computer {\n"
            " chain output { type filter hook output priority 0; policy drop;\n"
            + allowed
            + "\n  counter drop\n }\n"
            " chain input { type filter hook input priority 0; policy drop;\n"
            f'  iifname "uplink" ip saddr {self.gateway} ip daddr {self.device} '
            "ct state established,related counter accept\n"
            "  counter drop\n }\n"
            " chain forward { type filter hook forward priority 0; policy drop; }\n"
            "}\n"
        )

    def product_rules(self):
        """DNAT public product addresses to the gateway (v3.6 F-11).

        nat output runs before filter output, so a rewritten packet must
        still pass the same per-port gateway rule; nothing else is admitted.
        """
        if not self.product_web_ports:
            return None
        blocks = ", ".join(PRODUCT_BLOCKS)
        ports = ", ".join(map(str, self.product_web_ports))
        return (
            "table ip products {\n"
            " chain output { type nat hook output priority -100; policy accept;\n"
            f"  ip daddr {{ {blocks} }} tcp dport {{ {ports} }} "
            f"counter dnat to {self.gateway}\n"
            " }\n"
            "}\n"
        )


async def command(*argv, stdin=None):
    process = await asyncio.create_subprocess_exec(
        *map(str, argv),
        stdin=asyncio.subprocess.PIPE
        if stdin is not None
        else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(15):
            out, err = await process.communicate(stdin)
    except BaseException as error:
        if process.returncode is None:
            process.kill()
        try:
            if isinstance(error, TimeoutError):
                from .diagnostics import host_health

                logging.getLogger(__name__).error(
                    "Native network command timeout: executable=%s pid=%s health=%s",
                    argv[0],
                    process.pid,
                    json.dumps(await asyncio.to_thread(host_health, (process.pid,))),
                )
        finally:
            await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(
            f"native network command {argv[0]} failed: "
            + err.decode(errors="replace")[-1000:]
        )
    return out


async def read_network(*argv):
    """Retry only these side-effect-free discovery reads after a reaped timeout."""
    if argv not in {
        ("ip", "-j", "-4", "route", "show", "table", "all"),
        ("ip", "-j", "-4", "address", "show"),
    }:
        raise ValueError("native network retry requires a declared discovery read")
    try:
        return await command(*argv)
    except TimeoutError:
        # command() has killed and joined the exact previous process. There
        # was no namespace or rule mutation to replay, and no World was bound.
        logging.getLogger(__name__).warning(
            "Rechecking native network discovery after timeout"
        )
        return await command(*argv)


class GatewayNetwork:
    """Own only one namespace/veth pair; never alter host-wide firewall state."""

    def __init__(self, policy: GatewayPolicy):
        self.policy = policy
        suffix = uuid.uuid4().hex[:10]
        self.name, self.host_link = "lw-" + suffix, "lwh" + suffix
        self.namespace_created = False
        self.link_created = False
        self.ready = False
        # Whether public product addresses reach the gateway in this run.
        self.public_product_addresses = False

    async def start(self):
        try:
            return await complete_transaction(self._start())
        except asyncio.CancelledError:
            await self.close()
            raise

    async def _start(self):
        async with setup_lock():
            return await self._configure()

    async def _configure(self):
        if self.namespace_created or self.ready:
            raise RuntimeError("native network cannot start twice")
        # Overlapping connected routes can steal traffic from another run.
        routes = json.loads(
            await read_network("ip", "-j", "-4", "route", "show", "table", "all")
        )
        addresses = json.loads(await read_network("ip", "-j", "-4", "address", "show"))
        network = ipaddress.ip_network(self.policy.subnet)
        for route in routes:
            destination = route.get("dst", "default")
            if destination != "default" and network.overlaps(
                ipaddress.ip_network(destination)
            ):
                raise RuntimeError(
                    "native gateway subnet overlaps an existing host route"
                )
        for interface in addresses:
            for address in interface.get("addr_info", []):
                if ipaddress.ip_address(address["local"]) in network:
                    raise RuntimeError("native gateway subnet is already assigned")
        try:
            await command("ip", "netns", "add", self.name)
            self.namespace_created = True
            # Policy exists before any interface can deliver guest traffic.
            await command(
                "ip",
                "netns",
                "exec",
                self.name,
                "nft",
                "-f",
                "-",
                stdin=self.policy.rules().encode(),
            )
            await command(
                "ip",
                "link",
                "add",
                self.host_link,
                "type",
                "veth",
                "peer",
                "name",
                "uplink",
                "netns",
                self.name,
            )
            self.link_created = True
            await command(
                "ip",
                "address",
                "add",
                self.policy.gateway + "/30",
                "dev",
                self.host_link,
            )
            await command(
                "ip",
                "netns",
                "exec",
                self.name,
                "ip",
                "address",
                "add",
                self.policy.device + "/30",
                "dev",
                "uplink",
            )
            await command("ip", "link", "set", self.host_link, "up")
            await command(
                "ip", "netns", "exec", self.name, "ip", "link", "set", "uplink", "up"
            )
            await command(
                "ip", "netns", "exec", self.name, "ip", "link", "set", "lo", "up"
            )
            self.public_product_addresses = await self._route_product_blocks()
            self.ready = True
            return self
        except BaseException:
            await self.close()
            raise

    async def _route_product_blocks(self):
        """Optional realism layer; the gateway address keeps working without it.

        A carrier kernel without nftables NAT support cannot rewrite product
        addresses. The guest then resolves products to the gateway address as
        before, instead of failing the run.
        """
        rules = self.policy.product_rules()
        if rules is None:
            return False
        try:
            await command(
                "ip", "netns", "exec", self.name, "nft", "-f", "-",
                stdin=rules.encode(),
            )
            # DNAT needs a route for the original destination; the filter
            # still admits only the rewritten gateway packets.
            for block in PRODUCT_BLOCKS:
                await command(
                    "ip", "netns", "exec", self.name, "ip", "route", "add",
                    block, "via", self.policy.gateway, "dev", "uplink",
                )
        except RuntimeError as error:
            logging.getLogger(__name__).warning(
                "Public product addresses unavailable; using the gateway address: %s",
                error,
            )
            for argv in (
                ("nft", "delete", "table", "ip", "products"),
                *(("ip", "route", "del", block) for block in PRODUCT_BLOCKS),
            ):
                try:
                    await command("ip", "netns", "exec", self.name, *argv)
                except RuntimeError:
                    pass
            return False
        return True

    def wrap(self, argv):
        if not self.ready:
            raise RuntimeError("native network policy is not installed")
        return (
            "ip",
            "netns",
            "exec",
            self.name,
            "setpriv",
            "--no-new-privs",
            "--bounding-set=-all",
            "--inh-caps=-all",
            "--ambient-caps=-all",
            "--",
            *argv,
        )

    async def evidence(self, path: Path):
        if not self.ready:
            raise RuntimeError("native network policy is unavailable")
        rules = json.loads(
            await command(
                "ip", "netns", "exec", self.name, "nft", "-j", "list", "ruleset"
            )
        )
        path.write_text(
            json.dumps(
                {
                    "namespace": self.name,
                    "subnet": self.policy.subnet,
                    "ruleset": rules,
                },
                indent=2,
            )
            + "\n"
        )

    async def close(self):
        await complete_transaction(self._close())

    async def _close(self):
        self.ready = False
        # The provider first reaps its device. An occupied namespace is a
        # lifecycle error, not permission to kill unrelated host processes.
        if self.namespace_created:
            occupants = await command("ip", "netns", "pids", self.name)
            if occupants.strip():
                raise RuntimeError("native network still owns running processes")
        if self.link_created:
            await command("ip", "link", "delete", self.host_link)
            self.link_created = False
        if self.namespace_created:
            await command("ip", "netns", "delete", self.name)
            self.namespace_created = False
