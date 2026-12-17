"""Controller-selected HTTP destinations; a guest never selects an upstream."""

import ipaddress
import re
import ssl
from urllib.parse import unquote, urlsplit

import h11


PRODUCT_HOST_HEADER = b"x-lifeworld-product-host"
_HOP_HEADERS = {
    b"connection",
    b"keep-alive",
    b"proxy-connection",
    b"proxy-authorization",
    b"proxy-authenticate",
    b"upgrade",
    b"te",
    b"trailer",
}
_RESERVED_HEADERS = _HOP_HEADERS | {
    b"host",
    b"content-length",
    b"transfer-encoding",
    b"expect",
}
_DNS_NAME = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}"
)


def origin_target(value):
    """Keep bytes and queries intact, rejecting routes that can escape a prefix."""
    if (
        not isinstance(value, bytes)
        or not value.startswith(b"/")
        or value.startswith(b"//")
    ):
        raise h11.RemoteProtocolError("fixed upstream requires an origin-form target")
    path = value.split(b"?", 1)[0]
    if b"#" in value or any(c < 33 or c > 126 for c in value):
        raise h11.RemoteProtocolError("invalid upstream request target")
    decoded = path.decode("ascii")
    for _ in range(8):
        if (
            "\\" in decoded
            or decoded.startswith("//")
            or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
            or any(p in {".", ".."} for p in decoded.split("/"))
        ):
            raise h11.RemoteProtocolError("request path escapes its fixed upstream")
        try:
            next_value = unquote(decoded, errors="strict")
        except UnicodeError:
            raise h11.RemoteProtocolError("invalid request path encoding") from None
        if next_value == decoded:
            return value
        decoded = next_value
    raise h11.RemoteProtocolError("request path has excessive encoding")


def clean_request_headers(headers):
    excluded = set(_HOP_HEADERS)
    for name, value in headers:
        if name.lower() == b"connection":
            excluded.update(part.strip().lower() for part in value.split(b","))
    return [
        (name, value)
        for name, value in headers
        if name.lower() not in excluded
        and not name.lower().startswith((b"x-lifeworld-", b"x-forwarded-"))
        and name.lower() != b"forwarded"
    ]


class FixedUpstream:
    def __init__(self, url, *, host_mode, headers, forward_product_host):
        if (
            not isinstance(url, str)
            or not url.isascii()
            or url != url.strip()
            or any(ord(c) < 33 for c in url)
        ):
            raise ValueError("upstream URL must be explicit ASCII text")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or "?" in url
            or "#" in url
            or "\\" in url
        ):
            raise ValueError("invalid fixed upstream URL")
        self.host = parsed.hostname
        try:
            address = ipaddress.ip_address(self.host)
        except ValueError:
            if not _DNS_NAME.fullmatch(self.host) or parsed.scheme != "https":
                raise ValueError(
                    "DNS upstreams require HTTPS and a valid hostname"
                ) from None
        else:
            if address.is_unspecified or address.is_multicast:
                raise ValueError("invalid fixed upstream address")
            if parsed.scheme == "http" and not address.is_private:
                raise ValueError("plain HTTP upstreams must be private addresses")
        self.port = (
            parsed.port
            if parsed.port is not None
            else (443 if parsed.scheme == "https" else 80)
        )
        if not 1 <= self.port <= 65535:
            raise ValueError("invalid fixed upstream port")
        self.authority = parsed.netloc.encode("ascii")
        self.prefix = (parsed.path or "").rstrip("/").encode("ascii")
        origin_target(self.prefix + b"/")
        if (
            host_mode not in {"preserve", "upstream"}
            or type(forward_product_host) is not bool
        ):
            raise ValueError("invalid upstream Host policy")
        if forward_product_host and host_mode != "upstream":
            raise ValueError("forwarded product Host requires the transport Host")
        self.host_mode = host_mode
        self.forward_product_host = forward_product_host
        if type(headers) is not dict:
            raise ValueError("upstream headers must be an explicit mapping")
        self._headers = {}
        for name, value in headers.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("upstream headers must contain text")
            key = name.lower().encode("ascii")
            if (
                not re.fullmatch(rb"[a-z0-9!#$%&'*+.^_`|~-]+", key)
                or key in _RESERVED_HEADERS
                or key == PRODUCT_HOST_HEADER
                or key in self._headers
                or not value.isascii()
                or any(ord(c) < 32 or ord(c) == 127 for c in value)
            ):
                raise ValueError("invalid fixed upstream header")
            self._headers[key] = value.encode("ascii")
        self.ssl_context = (
            ssl.create_default_context() if parsed.scheme == "https" else None
        )

    async def prepare(self, request):
        return self.request(request)

    def request(self, request):
        if request.method == b"CONNECT" or any(
            k.lower() == b"upgrade" for k, _ in request.headers
        ):
            raise h11.RemoteProtocolError(
                "fixed upstream requires HTTP/1 without tunnels"
            )
        target = self.prefix + origin_target(request.target)
        hosts = [value for key, value in request.headers if key.lower() == b"host"]
        if len(hosts) != 1:
            raise h11.RemoteProtocolError("fixed upstream requires one explicit Host")
        original_host = hosts[0]
        headers = clean_request_headers(request.headers)
        replace = set(self._headers)
        if self.host_mode == "upstream":
            replace.add(b"host")
        headers = [(k, v) for k, v in headers if k.lower() not in replace]
        headers.extend(self._headers.items())
        if self.host_mode == "upstream":
            headers.append((b"host", self.authority))
        if self.forward_product_host:
            headers.append((PRODUCT_HOST_HEADER, original_host))
        headers.append((b"connection", b"close"))
        return h11.Request(method=request.method, target=target, headers=headers)

    async def connect(self):
        import asyncio

        options = {}
        if self.ssl_context is not None:
            options = {
                "ssl": self.ssl_context,
                "server_hostname": self.host,
                "ssl_handshake_timeout": 15,
            }
        # No ambient proxy, redirects, IP substitution, or insecure TLS fallback.
        return await asyncio.open_connection(self.host, self.port, **options)
