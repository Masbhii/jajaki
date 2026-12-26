"""SSRF guard for the website crawler. Check every URL, including every redirect hop."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

Resolver = Callable[[str], list[str]]


class BlockedURL(ValueError):
    pass


def system_resolver(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def check_url(url: str, resolve: Resolver = system_resolver) -> list[str]:
    """Return the vetted IPs. The client must connect to one of them with the original SNI."""
    if len(url) > 2048:
        raise BlockedURL("URL terlalu panjang.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise BlockedURL("URL tidak valid.") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise BlockedURL("Hanya http/https dengan host.")
    if parts.username or parts.password or port not in {None, 80, 443}:
        raise BlockedURL("Kredensial atau port tidak diizinkan.")
    try:
        addresses = resolve(parts.hostname)
    except OSError as exc:
        raise BlockedURL("Host tidak dapat di-resolve.") from exc
    if not addresses:
        raise BlockedURL("Host tidak punya alamat.")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError as exc:
            raise BlockedURL(f"Alamat tidak dapat dibaca: {address}") from exc
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise BlockedURL("Alamat non-publik diblokir.")
    return addresses


def pinned_request(url: str, resolve: Resolver = system_resolver) -> tuple[str, dict[str, str]]:
    """Rewrite a URL so httpx connects to a vetted IP while keeping Host and SNI.

    Usage: rewritten, headers = pinned_request(url)
           httpx.get(rewritten, headers=headers, extensions={"sni_hostname": host},
                     follow_redirects=False)
    """
    addresses = check_url(url, resolve)
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    ip = addresses[0]
    ip_literal = f"[{ip}]" if ":" in ip else ip
    rewritten = f"{parts.scheme}://{ip_literal}{port}{parts.path or '/'}"
    if parts.query:
        rewritten += "?" + parts.query
    return rewritten, {"Host": host, "X-Forwarded-Host": host}
