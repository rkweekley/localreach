"""SSRF-safe HTTP fetching shared by every module that loads a remote page.

The server fetches URLs an operator typed or a discovery source supplied. A
naive fetch lets that URL reach the host's own services (`127.0.0.1`,
`192.168.0.1`, cloud metadata at `169.254.169.254`) or lets DNS rebinding swap
a public answer for a private one between the check and the connect.

`safe_fetch` closes both holes:

1. Every hostname is resolved once, and *every* returned address must be
   globally routable. Anything private, loopback, link-local, reserved,
   multicast or unspecified is refused before a socket is opened.
2. The socket is opened to the exact address that was validated (the validated
   IP is passed to the connection), while TLS SNI and certificate verification
   still use the original hostname.
3. Redirects are followed manually and re-validated at every hop, so a public
   page cannot bounce us to a private one.

Only http and https are supported. Callers keep their own error contracts by
translating `SafeFetchError` into their existing result shapes.
"""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field

DEFAULT_UA = "LocalReachBot/1.0 (+https://reach.cyberalsolutions.com)"
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^\s;\"']+)", re.I)


class SafeFetchError(Exception):
    """Base for every refusal or transport failure from safe_fetch."""


class UnsafeAddressError(SafeFetchError):
    """The URL points at (or resolves to) a non-public address, or is invalid."""


class ResolveError(SafeFetchError):
    """The hostname could not be resolved."""


class FetchError(SafeFetchError):
    """The request could not be completed."""

    def __init__(self, message: str, *, ssl_error: bool = False, cause: BaseException | None = None):
        super().__init__(message)
        self.ssl_error = ssl_error
        self.cause = cause


@dataclass
class Response:
    url: str
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    elapsed: float = 0.0

    @property
    def text(self) -> str:
        charset = "utf-8"
        match = _CHARSET_RE.search(self.headers.get("content-type", ""))
        if match:
            charset = match.group(1).strip()
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


def is_public_ip(addr: str) -> bool:
    """True only for globally routable unicast addresses."""
    try:
        ip = ipaddress.ip_address(str(addr).split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or not ip.is_global
    )


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    out: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if addr not in out:
            out.append(addr)
    return out


def resolve_host(host: str, *, resolver=None) -> list[str]:
    """Resolve `host` and return its addresses, refusing any non-public one."""
    if not host:
        raise UnsafeAddressError("URL has no hostname")
    try:
        addrs = (resolver or _default_resolver)(host)
    except socket.gaierror as exc:
        raise ResolveError(f"Could not resolve {host}") from exc
    except UnicodeError as exc:
        raise UnsafeAddressError(f"Invalid hostname: {host}") from exc
    if not addrs:
        raise ResolveError(f"Could not resolve {host}")
    for addr in addrs:
        if not is_public_ip(addr):
            raise UnsafeAddressError(
                f"{host} resolves to a private address ({addr}); refusing to fetch it"
            )
    return addrs


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects to a pre-validated IP, not re-resolves DNS."""

    def __init__(self, host: str, port: int, ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._validated_ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._validated_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a validated IP, with SNI and cert checks on the original host."""

    def __init__(self, host: str, port: int, ip: str, timeout: float, context: ssl.SSLContext):
        super().__init__(host, port, timeout=timeout, context=context)
        self._validated_ip = ip
        self._ssl_context = context

    def connect(self) -> None:
        raw = socket.create_connection((self._validated_ip, self.port), self.timeout)
        try:
            self.sock = self._ssl_context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def _default_connection(ip: str, port: int, is_https: bool, host: str,
                        timeout: float) -> http.client.HTTPConnection:
    if is_https:
        ctx = ssl.create_default_context()
        return _PinnedHTTPSConnection(host, port, ip, timeout, ctx)
    return _PinnedHTTPConnection(host, port, ip, timeout)


def _host_header(host: str, port: int, default_port: int, explicit_port: int | None) -> str:
    shown = f"[{host}]" if ":" in host else host
    if explicit_port is not None and port != default_port:
        shown += f":{port}"
    return shown


def safe_fetch(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    max_bytes: int = 1_000_000,
    max_redirects: int = 5,
    resolver=None,
    connection_factory=None,
) -> Response:
    """GET `url` with SSRF protection. Returns the final response (any HTTP status).

    Raises UnsafeAddressError/ResolveError for refused or unresolvable hosts and
    FetchError for transport failures (timeouts, TLS, connection errors). HTTP
    error statuses are returned normally so callers can map them as before.
    """
    started = time.monotonic()
    current = url
    opener = connection_factory or _default_connection

    for hop in range(max_redirects + 1):
        try:
            parts = urllib.parse.urlsplit(current)
            scheme = (parts.scheme or "").lower()
            if scheme not in ("http", "https"):
                raise UnsafeAddressError(
                    f"Refusing to fetch {current!r}: only http and https are allowed"
                )
            host = (parts.hostname or "").rstrip(".")
            if not host:
                raise UnsafeAddressError("URL has no hostname")
            try:
                port = parts.port
            except ValueError as exc:
                raise UnsafeAddressError(f"Invalid port in {current!r}") from exc
        except SafeFetchError:
            raise

        default_port = 443 if scheme == "https" else 80
        port = port or default_port

        addrs = resolve_host(host, resolver=resolver)
        ip = addrs[0]

        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query

        req_headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "close",
            "Host": _host_header(host, port, default_port, parts.port),
        }
        for k, v in (headers or {}).items():
            req_headers[k] = v

        conn = None
        try:
            conn = opener(ip, port, scheme == "https", host, timeout)
            conn.request("GET", path, headers=req_headers)
            resp = conn.getresponse()
            status = resp.status
            raw_headers = resp.getheaders()
            body = resp.read(max_bytes)
        except SafeFetchError:
            raise
        except ssl.SSLError as exc:
            raise FetchError(f"TLS error: {exc}", ssl_error=True, cause=exc) from exc
        except Exception as exc:  # noqa: BLE001 - transport failures share one shape
            raise FetchError(f"{type(exc).__name__}: {exc}", cause=exc) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

        resp_headers = {str(k).lower(): str(v) for k, v in (raw_headers or [])}

        if status in REDIRECT_STATUSES and resp_headers.get("location"):
            if hop >= max_redirects:
                raise FetchError(f"Too many redirects fetching {url}")
            current = urllib.parse.urljoin(current, resp_headers["location"])
            continue

        return Response(
            url=current,
            status=status,
            headers=resp_headers,
            body=body,
            elapsed=time.monotonic() - started,
        )

    raise FetchError(f"Too many redirects fetching {url}")
