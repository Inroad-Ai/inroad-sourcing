"""The one place a hostname gets turned into IP addresses that are safe to
connect to. Centralized and the only path SSRFSafeNetworkBackend (and
therefore SafeFetcher) can take - nothing else in this codebase should do
its own socket.getaddrinfo call for outbound discovery traffic.

DNS-rebinding limitation, stated honestly: resolution happens here and the
TCP connect happens immediately afterward in the same connect_tcp call, so
the window between "we checked this IP" and "the OS actually connects to
it" is as small as this process can make it without kernel-level IP
pinning. It is not zero. A sufficiently fast rebind between our getaddrinfo
call and the kernel's connect() syscall is not eliminated by this design -
it is reduced to that single syscall gap rather than left open across an
entire request's lifetime (which is what resolving once and reusing a
hostname-based connection would do)."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

_METADATA_DENYLIST = {
    ipaddress.ip_address("169.254.169.254"),  # AWS/GCP/Azure metadata
    ipaddress.ip_address("fd00:ec2::254"),  # AWS IMDSv2 IPv6
}

_ALLOWED_SCHEMES = {"http", "https"}
_HTTPS_PORT = 443


class UnsafeURLError(Exception):
    pass


def validate_url_shape(url: str) -> str:
    """Scheme and credential checks that don't need DNS - cheap, so run
    them before ever touching the network. Returns the hostname."""
    parts = urlsplit(url)
    if parts.scheme not in _ALLOWED_SCHEMES:
        raise UnsafeURLError(f"unsupported scheme: {parts.scheme!r}")
    if parts.username or parts.password:
        raise UnsafeURLError("credentials embedded in URL are not allowed")
    if not parts.hostname:
        raise UnsafeURLError("URL has no hostname")
    return parts.hostname


def validate_allowed_destination(url: str, allowed_hosts: frozenset[str]) -> None:
    """Strict destination check for callers that talk to a fixed set of
    API hosts. Layered on top of validate_url_shape and the connect-time IP
    validation, never instead of them: exact (not suffix) host match, https
    only, and no non-default port. A trailing-dot host, an IP literal or a
    look-alike (api.lever.co.evil.com) simply is not in the set."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise UnsafeURLError(f"only https is allowed, got {parts.scheme!r}")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("invalid port") from exc
    if port not in (None, _HTTPS_PORT):
        raise UnsafeURLError(f"port {port} is not allowed")
    if parts.hostname not in allowed_hosts:
        raise UnsafeURLError(f"host {parts.hostname!r} is not an allowed destination")


def _is_unsafe_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or ip in _METADATA_DENYLIST
    )


def resolve_and_validate(
    hostname: str,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolves hostname and rejects it outright if any resolved address is
    unsafe - a hostname that resolves to even one private/internal address
    alongside public ones is treated as unsafe, not selectively fetched."""
    try:
        addrinfo = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"DNS resolution failed for {hostname!r}: {exc}") from exc

    resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for family, _type, _proto, _canonname, sockaddr in addrinfo:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        ip = ipaddress.ip_address(sockaddr[0])
        resolved.append(ip)

    if not resolved:
        raise UnsafeURLError(f"DNS resolution returned no usable address for {hostname!r}")

    for ip in resolved:
        if _is_unsafe_ip(ip):
            raise UnsafeURLError(f"{hostname!r} resolved to unsafe address {ip}")

    return resolved
