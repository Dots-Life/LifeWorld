"""Fixed TCP forwards from the isolated device network to product services.

The application target exposes only product routes; the model target is the
existing role-authenticated model service. Neither forward carries World time
RPC, CUA control, verifier access, or dynamically selected destinations.
"""

from builtins import ExceptionGroup
import asyncio
import ipaddress

import h11

from .product_tls import validate_domains
from .calendar import CalendarClosedError
from .http_gateway import forward_http
from .upstream import FixedUpstream


class GatewayRelays:
    def __init__(self, address, targets, *, product_time=None, product_operation=None):
        self.address = str(ipaddress.IPv4Address(address))
        self.targets = targets
        self.product_time = product_time
        self.product_operation = product_operation
        self.servers = []
        self.tasks = set()
        self.closing = False
        self.tls_context = None
        self.product_ca = None
        self.product_domains = ()
        self.upstreams = {}
        ports = set()
        for target in targets:
            if type(target) is not dict or set(target) - {"tls_domains"} != {
                "port",
                "upstream",
                "surface",
            }:
                raise ValueError("invalid fixed gateway target")
            if target["surface"] not in {"product", "model"}:
                raise ValueError("gateway target requires a product or model surface")
            if type(target["port"]) is not int or not 1 <= target["port"] <= 65535:
                raise ValueError("invalid gateway TCP port")
            upstream = target["upstream"]
            if type(upstream) is not dict or set(upstream) != {"url", "host_mode", "headers", "forward_product_host"}:
                raise ValueError("invalid fixed upstream configuration")
            destination = FixedUpstream(**upstream)
            if destination.forward_product_host and target["surface"] != "product":
                raise ValueError("only a product upstream may forward a product Host")
            self.upstreams[target["port"]] = destination
            if target["port"] in ports:
                raise ValueError("duplicate gateway listener")
            ports.add(target["port"])
            if "tls_domains" in target:
                if target["port"] != 443 or self.product_domains or target["surface"] != "product":
                    raise ValueError("product TLS requires one fixed 443 listener")
                self.product_domains = validate_domains(target["tls_domains"])

    async def prepare_tls(self, directory, epoch_ns):
        if self.product_domains:
            from .product_tls import prepare

            self.tls_context, self.product_ca = await asyncio.to_thread(
                prepare, directory, self.product_domains, epoch_ns
            )

    async def start(self):
        if any(target["surface"] == "product" for target in self.targets) and (
            self.product_time is None or self.product_operation is None
        ):
            raise RuntimeError("product gateway requires World time and admission")
        if self.product_domains and self.tls_context is None:
            raise RuntimeError("product TLS was not prepared")
        try:
            for target in self.targets:

                async def connected(reader, writer, destination=target):
                    await self.forward(reader, writer, destination)

                self.servers.append(
                    await asyncio.start_server(
                        connected, self.address, target["port"],
                        **({"ssl": self.tls_context, "ssl_handshake_timeout": 15}
                           if "tls_domains" in target else {}),
                    )
                )
        except BaseException:
            await self.close()
            raise

    async def forward(self, reader, writer, target):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            if self.closing or len(self.tasks) > 1024:
                return
            await forward_http(reader, writer, self.upstreams[target["port"]],
                               product_time=self.product_time if target["surface"] == "product" else None,
                               admission=self.product_operation if target["surface"] == "product" else None,
                               cancel_on_client_eof=lambda: target["surface"] == "model")
        except (OSError, TimeoutError, ExceptionGroup, h11.ProtocolError, CalendarClosedError):
            # Socket failures close the real stream; never invent a response or
            # retry an application/model operation with ambiguous side effects.
            pass
        finally:
            writer.close()
            self.tasks.discard(task)

    async def close(self):
        self.closing = True
        for server in self.servers:
            server.close()
        # Python 3.13 waits for accepted connections in wait_closed(). Retire
        # their request tasks first, including requests awaiting an upstream.
        pending = tuple(self.tasks)
        for task in pending:
            task.cancel()
        errors = []
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as error:
                errors.append(error)
        for server in self.servers:
            try:
                await server.wait_closed()
            except Exception as error:
                errors.append(error)
        self.servers.clear()
        if errors:
            raise ExceptionGroup("native gateway cleanup failed", errors)
