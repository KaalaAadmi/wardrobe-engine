"""The guard for every outside URL (shop pages, product images, Discord CDN images, webhooks, weather).

A buy-check link or image URL can point anywhere, including this box's own services. So:
- http/https only, ports 80 and 443 only, no credentials in the URL, no single-label hosts
- FETCH_BLOCKED_DOMAINS refused outright (the domain and its subdomains)
- the host is resolved and every address must be public (ipaddress .is_global), after unwrapping
  IPv4-mapped, NAT64 (64:ff9b::/96, 64:ff9b:1::/48), 6to4 and Teredo addresses
- the connection goes to the IP that was checked (pinned), with the original Host header and TLS SNI,
  so a second DNS answer can't swap in a private address
- at most 5 redirects, each checked the same way
- one deadline for the whole fetch (10 s) and a cap on the decoded body (5 MB pages, 10 MB images)

Configured internal services (Immich, LiteLLM, browserless) are not outside content and don't go
through here; browserless is only ever handed URLs that passed check_public().
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx

from .config import get_settings

MAX_REDIRECTS = 5
DEADLINE_S = 10.0
PAGE_CAP = 5 * 1024 * 1024
IMAGE_CAP = 10 * 1024 * 1024
ALLOWED_PORTS = {80, 443}
REDIRECT_CODES = {301, 302, 303, 307, 308}

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BROWSER_HEADERS = {"User-Agent": UA, "Accept-Language": "en-IE,en;q=0.9",
                   "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/*;q=0.8,*/*;q=0.5"}

NAT64 = [ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48")]


class FetchBlocked(Exception):
    """Refused by policy (private address, bad scheme/port, blocked domain, too many redirects)."""


class FetchFailed(Exception):
    """Allowed, but it didn't work (DNS failure, timeout, connection error, body too large)."""


@dataclass
class Fetched:
    url: str          # final URL after redirects
    status: int
    headers: httpx.Headers
    content: bytes

    @property
    def text(self) -> str:
        charset = "utf-8"
        ctype = self.headers.get("content-type", "")
        if "charset=" in ctype:
            charset = ctype.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.content.decode(charset, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")


# ---------- address checks ----------

def unwrap(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The IPv4 address an IPv6 address really leads to, if it embeds one."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip.sixtofour:
            return ip.sixtofour
        if ip.teredo:
            return ip.teredo[1]
        if any(ip in net for net in NAT64):
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    inner = unwrap(ip)
    if inner is not ip:
        return inner.is_global
    return ip.is_global


async def _system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        a = info[4][0]
        if a not in seen:
            seen.append(a)
    return seen


# Swappable in tests (e.g. a rebinding resolver)
resolver = _system_resolver


def check_url(url: str) -> tuple[httpx.URL, str, int]:
    """Static checks on a URL. Returns (parsed, host, port)."""
    try:
        u = httpx.URL(url)
    except Exception as e:  # noqa: BLE001
        raise FetchBlocked(f"not a valid URL: {e}") from e
    if u.scheme not in ("http", "https"):
        raise FetchBlocked(f"only http and https are allowed (got {u.scheme or 'none'})")
    if u.userinfo:
        raise FetchBlocked("URLs with a username or password are not allowed")
    host = (u.host or "").lower().rstrip(".")
    if not host:
        raise FetchBlocked("URL has no host")
    port = u.port or (443 if u.scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise FetchBlocked(f"port {port} is not allowed (80 and 443 only)")
    for d in get_settings().fetch_blocked_domains:
        if host == d or host.endswith("." + d):
            raise FetchBlocked(f"{host} is on FETCH_BLOCKED_DOMAINS")
    try:
        ipaddress.ip_address(host)
        is_literal = True
    except ValueError:
        is_literal = False
    if not is_literal and "." not in host:
        raise FetchBlocked(f"{host} is not a public hostname")
    return u, host, port


async def pin(host: str, port: int) -> str:
    """Resolve once and return an address to connect to; every answer must be public."""
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        try:
            addrs = await resolver(host, port)
        except (OSError, socket.gaierror) as e:
            raise FetchFailed(f"couldn't resolve {host}: {e}") from e
    if not addrs:
        raise FetchFailed(f"{host} has no addresses")
    bad = [a for a in addrs if not is_public(a)]
    if bad:
        raise FetchBlocked(f"{host} resolves to a non-public address ({bad[0]})")
    return addrs[0]


async def check_public(url: str) -> str:
    """Check a URL without fetching it (for handing to browserless). Returns the normalised URL."""
    u, host, port = check_url(url)
    await pin(host, port)
    return str(u)


# ---------- fetching ----------

async def fetch(url: str, *, max_bytes: int = PAGE_CAP, deadline: float = DEADLINE_S,
                method: str = "GET", json_body: dict | None = None, headers: dict | None = None) -> Fetched:
    """Fetch an outside URL under the guard. Raises FetchBlocked or FetchFailed."""
    try:
        async with asyncio.timeout(deadline):
            return await _fetch(url, max_bytes, method, json_body, headers)
    except TimeoutError as e:
        raise FetchFailed(f"took longer than {deadline:g} s") from e


async def _fetch(url: str, max_bytes: int, method: str, json_body: dict | None, headers: dict | None) -> Fetched:
    current = url
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=DEADLINE_S) as client:
        for hop in range(MAX_REDIRECTS + 1):
            u, host, port = check_url(current)
            ip = await pin(host, port)
            target = u.copy_with(host=ip)
            default_port = 443 if u.scheme == "https" else 80
            req_headers = {**BROWSER_HEADERS, **(headers or {}),
                           "Host": host if port == default_port else f"{host}:{port}"}
            ext = {"sni_hostname": host} if u.scheme == "https" else {}
            try:
                async with client.stream(method, target, headers=req_headers, json=json_body, extensions=ext) as r:
                    if r.status_code in REDIRECT_CODES and r.headers.get("location"):
                        if hop == MAX_REDIRECTS:
                            raise FetchBlocked(f"more than {MAX_REDIRECTS} redirects")
                        current = urljoin(str(u), r.headers["location"])
                        if r.status_code == 303 or (r.status_code in (301, 302) and method != "GET"):
                            method, json_body = "GET", None
                        continue
                    declared = r.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > max_bytes:
                        raise FetchFailed(f"response is {int(declared)} bytes; the cap is {max_bytes}")
                    body = bytearray()
                    async for chunk in r.aiter_bytes():  # decoded bytes, so compression can't dodge the cap
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            raise FetchFailed(f"response is over the {max_bytes}-byte cap")
                    return Fetched(url=str(u), status=r.status_code, headers=r.headers, content=bytes(body))
            except httpx.HTTPError as e:
                raise FetchFailed(f"couldn't fetch {host}: {type(e).__name__}: {e}") from e
    raise FetchBlocked(f"more than {MAX_REDIRECTS} redirects")


async def fetch_image(url: str) -> bytes:
    r = await fetch(url, max_bytes=IMAGE_CAP)
    if r.status >= 400:
        raise FetchFailed(f"image returned {r.status}")
    return r.content
