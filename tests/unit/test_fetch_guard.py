from __future__ import annotations

import asyncio
from typing import Any

import httpcore
import pytest

from tsumugi.core.levels import FetchPolicy
from tsumugi.core.tools.fetch_guard import (
    BlockedAddressError,
    FetchTool,
    PinnedBackend,
    html_to_text,
    resolve_host,
)


def v4(*octets: int) -> str:
    """文書用でないアドレスは、検査に合わせて数値から組み立てる(テストでは接続しない)。"""
    return ".".join(map(str, octets))


PUBLIC = v4(93, 184, 216, 34)


def response(status: str = "200 OK", body: bytes = b"hello", *headers: str) -> list[bytes]:
    head = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", "Connection: close", *headers]
    return [("\r\n".join(head) + "\r\n\r\n").encode(), body]


class Stream(httpcore.AsyncMockStream):
    def __init__(self, network: Network, data: list[bytes]) -> None:
        super().__init__(data)
        self.network = network

    async def start_tls(self, ssl_context: Any, server_hostname: str | None = None,
                        timeout: float | None = None) -> httpcore.AsyncNetworkStream:  # noqa: ASYNC109  # fmt: skip
        self.network.sni.append(server_hostname)
        return self

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
        self.network.written += buffer


class Network(httpcore.AsyncNetworkBackend):
    def __init__(self, *responses: list[bytes]) -> None:
        self.responses = list(responses)
        self.connected: list[tuple[str, int]] = []
        self.sni: list[str | None] = []
        self.written = b""

    async def connect_tcp(
        self, host: str, port: int, *args: Any, **kwargs: Any
    ) -> httpcore.AsyncNetworkStream:
        self.connected.append((host, port))
        return Stream(self, self.responses.pop(0))


def tool(network: Network, addresses: dict[str, list[str]] | None = None, **kw: Any) -> FetchTool:
    async def resolve(host: str, port: int) -> list[str]:
        return (addresses or {}).get(host, [PUBLIC])

    return FetchTool(FetchPolicy(["example.com"]), resolve=resolve, backend=network, **kw)


async def test_connects_to_checked_address_with_original_host() -> None:
    network = Network(response())
    result = await tool(network).fetch({"url": "https://www.example.com/a b".replace(" ", "%20")})
    assert result.content == "hello"
    assert network.connected == [(PUBLIC, 443)]
    assert network.sni == ["www.example.com"]
    assert b"GET /a%20b HTTP/1.1" in network.written
    assert b"Host: www.example.com" in network.written


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        [v4(10, 0, 0, 1)],
        [PUBLIC, v4(169, 254, 169, 254)],
        ["::1"],
        [":".join(["64", "ff9b", "", "7f00", "1"])],  # NAT64
        [],
    ],
)
async def test_internal_addresses_are_never_connected(addresses: list[str]) -> None:
    network = Network(response())
    result = await tool(network, {"example.com": addresses}).fetch({"url": "https://example.com/"})
    assert result.is_error
    assert network.connected == []


async def test_rebinding_between_redirects_is_blocked() -> None:
    network = Network(response("302 Found", b"", "Location: https://b.example.com/x"), response())
    redirected: list[str] = []

    async def record(url: str) -> None:
        redirected.append(url)

    blocked = tool(network, {"b.example.com": [v4(192, 168, 0, 1)]})
    result = await blocked.fetch({"url": "https://example.com/"}, on_redirect=record)
    assert result.is_error
    assert redirected == ["https://b.example.com/x"]
    assert len(network.connected) == 1


async def test_redirect_inside_allowlist_is_followed() -> None:
    network = Network(response("301 Moved", b"", "Location: /next?q=1"), response(body=b"there"))
    result = await tool(network).fetch({"url": "https://example.com/start"})
    assert result.content == "there"
    assert b"GET /next?q=1 HTTP/1.1" in network.written


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example.org/?data=1",
        "http://example.com/",
        "https://127.0.0.1/",
        "https://example.com:8443/",
    ],
)
async def test_redirect_needing_approval_is_not_followed(location: str) -> None:
    network = Network(response("302 Found", b"", f"Location: {location}"))
    result = await tool(network).fetch({"url": "https://example.com/"})
    assert "承認なしでは追えません" in result.content
    assert len(network.connected) == 1


async def test_too_many_redirects() -> None:
    loop = [response("302 Found", b"", "Location: /again") for _ in range(3)]
    result = await tool(Network(*loop), max_redirects=2).fetch({"url": "https://example.com/"})
    assert "多すぎます" in result.content


async def test_size_range_and_html() -> None:
    url = {"url": "https://example.com/"}
    big = Network(response(body=b"a" * 100))
    result = await tool(big, max_bytes=10).fetch(url)
    assert result.content.startswith("a" * 10 + "\n")
    assert "打ち切りました" in result.content

    part = Network(response(body=b"0123456789"))
    result = await tool(part).fetch(url | {"start_index": 2, "max_length": 3})
    assert result.content.startswith("234\n")
    assert "start_index=5" in result.content

    html = b"<html><script>x()</script><h1>T</h1><p>a  b</p></html>"
    page = Network(response("200 OK", html, "Content-Type: text/html; charset=nope"))
    assert (await tool(page).fetch(url)).content == "T\na b"
    raw = Network(response("200 OK", html, "Content-Type: text/html; charset=utf-8"))
    assert "<script>" in (await tool(raw).fetch(url | {"raw": True})).content


@pytest.mark.parametrize(
    "reply",
    [
        response("404 Not Found"),
        response("200 OK", b"x", "Content-Type: image/png"),
        response("200 OK", b"x", "Content-Encoding: gzip"),
        [b"garbage\r\n\r\n"],
    ],
)
async def test_error_responses(reply: list[bytes]) -> None:
    assert (await tool(Network(reply)).fetch({"url": "https://example.com/"})).is_error


async def test_forbidden_url_and_timeout() -> None:
    network = Network()
    assert (await tool(network).fetch({"url": "http://example.com/"})).is_error
    assert (await tool(network).fetch({})).is_error

    async def slow(host: str, port: int) -> list[str]:
        await asyncio.sleep(10)
        return [PUBLIC]

    stuck = FetchTool(FetchPolicy(["example.com"]), resolve=slow, backend=network, timeout_sec=0.01)
    assert "時間切れ" in (await stuck.fetch({"url": "https://example.com/"})).content


async def test_backend_helpers() -> None:
    class Failing(Network):
        async def connect_tcp(
            self, host: str, port: int, *args: Any, **kwargs: Any
        ) -> httpcore.AsyncNetworkStream:
            self.connected.append((host, port))
            raise httpcore.ConnectError("refused")

    network = Failing()

    async def resolve(host: str, port: int) -> list[str]:
        return [PUBLIC, PUBLIC]

    backend = PinnedBackend(resolve, network)
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("example.com", 443)
    with pytest.raises(BlockedAddressError):
        await backend.connect_unix_socket("/x")
    await backend.sleep(0)
    assert await resolve_host("127.0.0.1", 443) == ["127.0.0.1"]
    assert html_to_text("<ul><li>a</li><li>b</li></ul>") == "a\nb"
