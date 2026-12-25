"""内蔵の fetch(docs/DESIGN.md 4.2 節の resolver の詳細、4.7 節)。

- URL の判定は、リダイレクトのたびにやり直す。承認なしで追うのは、行き先が L1 の場合だけ。
- 名前解決した IP をすべて検査し、**検査した IP に接続する**(解決し直させない)。
  TLS の SNI と証明書の検証、`Host` ヘッダーは、元のホスト名のまま。
- 環境変数のプロキシは使わない。サイズと時間に上限がある。
"""

from __future__ import annotations

import asyncio
import logging
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlsplit

import httpcore

from tsumugi.core.audit import mask_secrets
from tsumugi.core.levels import FetchPolicy, is_blocked_address
from tsumugi.core.llm.base import ToolSpec
from tsumugi.core.types import Level, ToolResult

logger = logging.getLogger(__name__)

Resolver = Callable[[str, int], Awaitable[list[str]]]

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_TEXT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml+xml",
               "application/rss+xml", "application/atom+xml")  # fmt: skip
DEFAULT_LENGTH = 20_000
MAX_LENGTH = 50_000

FETCH_SPEC = ToolSpec(
    "fetch.fetch",
    "https の URL の内容をテキストで取得する。",
    {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "https の URL"},
            "max_length": {"type": "integer", "description": "返す最大の文字数"},
            "start_index": {"type": "integer", "description": "返し始める文字の位置"},
            "raw": {"type": "boolean", "description": "HTML をそのまま返す"},
        },
        "required": ["url"],
    },
)


class BlockedAddressError(Exception):
    """接続先の IP アドレスが、許可されない範囲にある。"""


async def resolve_host(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """名前を解決して検査し、その IP アドレスに接続する。"""

    def __init__(self, resolve: Resolver, inner: httpcore.AsyncNetworkBackend) -> None:
        self._resolve = resolve
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore の定義)
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self._resolve(host, port)
        # 1 つでも内部のアドレスがあれば、接続しない
        if not addresses or any(is_blocked_address(a) for a in addresses):
            raise BlockedAddressError("接続先の IP アドレスは許可されていません")
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
        assert error is not None
        raise error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore の定義)
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddressError("UNIX ソケットは使えません")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _TextExtractor(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "template", "svg"})
    _BLOCK = frozenset(
        {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
         "pre", "table", "ul", "ol"}
    )  # fmt: skip

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).split("\n"))
    return "\n".join(line for line in lines if line)


def _request_url(url: str) -> httpcore.URL:
    """判定に使ったのと同じ解析結果から、接続先を組み立てる(解析の違いで抜けないように)。"""
    parts = urlsplit(url)
    host = parts.netloc.partition(":")[0].lower()
    target = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        target += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    return httpcore.URL(
        scheme=b"https",
        host=host.encode("ascii"),
        port=parts.port,
        target=target.encode("ascii"),
    )


def _header(response: httpcore.Response, name: bytes) -> str:
    for key, value in response.headers:
        if key.lower() == name:
            return value.decode("latin-1")
    return ""


def _error(text: str) -> ToolResult:
    return ToolResult(text, is_error=True)


class FetchTool:
    def __init__(
        self,
        policy: FetchPolicy,
        *,
        max_bytes: int = 2 * 1024 * 1024,
        timeout_sec: float = 30,
        max_redirects: int = 5,
        resolve: Resolver = resolve_host,
        backend: httpcore.AsyncNetworkBackend | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._policy = policy
        self._max_bytes = max_bytes
        self._timeout = timeout_sec
        self._max_redirects = max_redirects
        self._resolve = resolve
        self._backend = backend or httpcore.AnyIOBackend()
        self._ssl_context = ssl_context

    async def fetch(
        self,
        arguments: dict[str, Any],
        *,
        on_redirect: Callable[[str], Awaitable[None]] | None = None,
    ) -> ToolResult:
        """`arguments` は ToolGate の判定(と承認)を通ったもの。"""
        url = arguments.get("url")
        if not isinstance(url, str) or self._policy.evaluate(url).level >= Level.L4:
            return _error("この URL は取得できません")
        try:
            async with asyncio.timeout(self._timeout):
                return await self._follow(url, arguments, on_redirect)
        except BlockedAddressError as e:
            return _error(str(e))
        except TimeoutError:
            return _error("取得が時間切れになりました")
        except (
            OSError,
            UnicodeError,
            httpcore.NetworkError,
            httpcore.TimeoutException,
            httpcore.ProtocolError,
            httpcore.UnsupportedProtocol,
        ) as e:
            return _error(f"取得に失敗しました({type(e).__name__})")

    async def _follow(
        self,
        url: str,
        arguments: dict[str, Any],
        on_redirect: Callable[[str], Awaitable[None]] | None,
    ) -> ToolResult:
        headers = [
            (b"User-Agent", b"tsumugi"),
            (b"Accept", b"text/html,text/plain,application/json,*/*;q=0.5"),
            (b"Accept-Encoding", b"identity"),
        ]
        async with httpcore.AsyncConnectionPool(
            network_backend=PinnedBackend(self._resolve, self._backend),
            ssl_context=self._ssl_context,
        ) as pool:
            for _ in range(self._max_redirects + 1):
                async with pool.stream("GET", _request_url(url), headers=headers) as response:
                    if response.status in _REDIRECTS:
                        location = _header(response, b"location")
                        target = self._policy.may_follow(url, location) if location else None
                        if target is None:
                            shown, _decision = self._policy.check_redirect(url, location)
                            return ToolResult(
                                "リダイレクトされましたが、承認なしでは追えません。必要なら、"
                                "次の URL で改めて fetch を呼んでください: "
                                + mask_secrets(shown)[:2000]
                            )
                        if on_redirect is not None:
                            await on_redirect(target)
                        url = target
                        continue
                    return await self._read(response, arguments)
        return _error("リダイレクトが多すぎます")

    async def _read(self, response: httpcore.Response, arguments: dict[str, Any]) -> ToolResult:
        if response.status >= 400:
            return _error(f"HTTP {response.status} が返りました")
        if _header(response, b"content-encoding").strip().lower() not in ("", "identity"):
            return _error("圧縮された応答には対応していません")
        content_type = _header(response, b"content-type").lower()
        mime = content_type.partition(";")[0].strip()
        if mime and not mime.startswith(_TEXT_TYPES) and not mime.endswith(("+json", "+xml")):
            return _error("テキストではない内容です")
        body = bytearray()
        truncated = False
        async for chunk in response.aiter_stream():
            body += chunk
            if len(body) > self._max_bytes:
                del body[self._max_bytes :]
                truncated = True
                break
        charset = content_type.partition("charset=")[2].partition(";")[0].strip(" \"'")
        try:
            text = bytes(body).decode(charset or "utf-8", "replace")
        except LookupError:
            text = bytes(body).decode("utf-8", "replace")
        if "html" in mime and not arguments.get("raw"):
            text = await asyncio.to_thread(html_to_text, text)
        start = max(0, arguments.get("start_index") or 0)
        length = arguments.get("max_length")
        length = DEFAULT_LENGTH if length is None else min(max(0, length), MAX_LENGTH)
        piece = text[start : start + length]
        if start + length < len(text):
            piece += f"\n…(続きがあります。start_index={start + length} で取得できます)"
        if truncated:
            piece += "\n…(大きすぎるため、途中で打ち切りました)"
        return ToolResult(piece)
