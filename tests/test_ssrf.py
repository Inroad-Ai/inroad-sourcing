"""SSRF protections: app/net/ssrf.py (resolution + IP validation) and
app/net/backend.py (the NetworkBackend that enforces it at connect time).
DNS resolution for loopback/private/metadata hostnames is local and
deterministic (no live network needed) - socket.getaddrinfo("localhost",
...) resolves from the OS hosts file/resolver cache, not a network call,
same as every other hostname->IP resolution these tests exercise."""

from __future__ import annotations

import socket

import httpcore
import httpx
import pytest

from app.net.backend import SSRFSafeNetworkBackend
from app.net.ssrf import UnsafeURLError, resolve_and_validate, validate_url_shape
from app.net.transport import SSRFSafeTransport


def test_rejects_unsupported_scheme():
    with pytest.raises(UnsafeURLError, match="unsupported scheme"):
        validate_url_shape("ftp://example.com/file")


def test_rejects_credentials_in_url():
    with pytest.raises(UnsafeURLError, match="credentials"):
        validate_url_shape("https://user:pass@example.com/")


def test_rejects_url_with_no_hostname():
    with pytest.raises(UnsafeURLError):
        validate_url_shape("https:///path")


def test_allows_valid_https_url():
    assert validate_url_shape("https://example.com/path") == "example.com"


def test_rejects_ipv4_loopback():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("127.0.0.1")


def test_rejects_localhost_hostname():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("localhost")


def test_rejects_ipv6_loopback():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("::1")


@pytest.mark.parametrize(
    "private_ip",
    ["10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1"],
)
def test_rejects_private_ipv4_ranges(private_ip):
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate(private_ip)


def test_rejects_link_local_ipv4():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("169.254.1.1")


def test_rejects_aws_metadata_ip():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("169.254.169.254")


def test_rejects_aws_imdsv2_ipv6_metadata():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("fd00:ec2::254")


def test_rejects_multicast_address():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("224.0.0.1")


def test_rejects_unspecified_address():
    with pytest.raises(UnsafeURLError, match="unsafe address"):
        resolve_and_validate("0.0.0.0")


def test_allows_public_ip_literal():
    # 93.184.216.34 is example.com's old IP - a stable, known-public literal.
    resolved = resolve_and_validate("1.1.1.1")
    assert len(resolved) >= 1


def test_dns_failure_raises_unsafe_url_error(monkeypatch):
    def fake_getaddrinfo(*args, **kwargs):
        raise socket.gaierror("name resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(UnsafeURLError, match="DNS resolution failed"):
        resolve_and_validate("nonexistent.invalid")


@pytest.mark.asyncio
async def test_network_backend_rejects_connect_to_unsafe_host():
    """connect_tcp raises httpcore.ConnectError directly - the
    httpx.ConnectError wrapping happens one layer up, in
    SSRFSafeTransport (see the end-to-end tests below)."""
    backend = SSRFSafeNetworkBackend()
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("localhost", 80)


@pytest.mark.asyncio
async def test_transport_rejects_unsafe_host_end_to_end():
    transport = SSRFSafeTransport()
    async with httpx.AsyncClient(transport=transport, timeout=5) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://127.0.0.1:9999/")
    await transport.aclose()


@pytest.mark.asyncio
async def test_transport_rejects_metadata_ip_end_to_end():
    transport = SSRFSafeTransport()
    async with httpx.AsyncClient(transport=transport, timeout=5) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("http://169.254.169.254/latest/meta-data/")
    await transport.aclose()


@pytest.mark.asyncio
async def test_transport_unix_socket_not_supported():
    backend = SSRFSafeNetworkBackend()
    with pytest.raises(NotImplementedError):
        await backend.connect_unix_socket("/tmp/whatever")
