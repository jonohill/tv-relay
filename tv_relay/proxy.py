"""Localhost HTTP proxy through which ffmpeg fetches HLS playlists and segments.

ffmpeg opens a new upstream connection for every AES-128 segment, so a slow TLS
path costs a full handshake per segment. The proxy rewrites playlist URIs to
point at itself, keeps upstream connections alive and prefetches segments.
"""

import asyncio
import contextlib
import logging
import posixpath
import re
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import urljoin, urlsplit

import httpx

from .channels import Channel
from .config import Settings

log = logging.getLogger("uvicorn.error")

_MAGIC = b"#EXTM3U"
_MAX_PLAYLIST = 1 << 20
_MAX_RESOURCES = 4096
_URI_ATTRIBUTE = re.compile(r'URI="([^"]*)"')
_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}")
_PLAYLIST_TAGS = ("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:")
_FORWARDED_HEADERS = ("content-type", "content-range")


class Kind(Enum):
    PLAYLIST = "playlist"
    SEGMENT = "segment"
    OTHER = "other"


class _Download:
    """An upstream response whose body can be read while it arrives."""

    def __init__(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str]
    ) -> None:
        self.status = 0
        self.headers: dict[str, str] = {}
        self._chunks: list[bytes] = []
        self._finished = False
        self._error: BaseException | None = None
        self._started = asyncio.Event()
        self._changed = asyncio.Condition()
        self._task = asyncio.create_task(self._run(client, url, headers))

    @property
    def failed(self) -> bool:
        return self._finished and self._error is not None

    def cancel(self) -> None:
        self._task.cancel()

    async def start(self) -> None:
        """Wait for the response head. Raises if no response arrived."""
        await self._started.wait()
        if self._error is not None and not self.status:
            raise self._error

    async def body(self) -> AsyncIterator[bytes]:
        """Yield the body. Raises if the download fails part way."""
        sent = 0
        while True:
            async with self._changed:
                await self._changed.wait_for(
                    lambda sent=sent: sent < len(self._chunks) or self._finished
                )
                chunks = self._chunks[sent:]
                finished = self._finished
            sent += len(chunks)
            for chunk in chunks:
                yield chunk
            if finished:
                if self._error is not None:
                    raise self._error
                return

    async def _run(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str]
    ) -> None:
        try:
            async with client.stream("GET", url, headers=headers) as response:
                self.status = response.status_code
                self.headers = {
                    k: v for k, v in response.headers.items() if k in _FORWARDED_HEADERS
                }
                self._started.set()
                async for chunk in response.aiter_bytes():
                    async with self._changed:
                        self._chunks.append(chunk)
                        self._changed.notify_all()
        except BaseException as e:
            self._error = e
            if not isinstance(e, Exception):
                raise
        finally:
            self._started.set()
            async with self._changed:
                self._finished = True
                self._changed.notify_all()


@dataclass
class _Resource:
    url: str
    kind: Kind
    prefetched: _Download | None = None


@dataclass
class _Reply:
    status: int
    headers: dict[str, str]
    body: AsyncIterator[bytes] | bytes
    on_close: list[Callable[[], None]] = field(default_factory=list)


class ProxySession:
    """The upstream resources of one ffmpeg run."""

    def __init__(self, proxy: "UpstreamProxy", channel: Channel, token: str) -> None:
        self._proxy = proxy
        self._channel = channel
        self.token = token
        self._resources: OrderedDict[str, _Resource] = OrderedDict()
        self._ids: dict[str, str] = {}
        self._order: dict[str, list[str]] = {}
        self._parent: dict[str, str] = {}
        self._position: dict[str, str] = {}

    def register(self, url: str, kind: Kind) -> str:
        """Return the local URL that serves url."""
        return self._url(url, kind, self._register(url, kind))

    def _register(self, url: str, kind: Kind) -> str:
        rid = self._ids.get(url)
        if rid is not None:
            self._resources.move_to_end(rid)
            return rid
        rid = secrets.token_urlsafe(12)
        self._ids[url] = rid
        self._resources[rid] = _Resource(url, kind)
        while len(self._resources) > _MAX_RESOURCES:
            old_id, old = self._resources.popitem(last=False)
            self._forget(old_id, old)
        return rid

    def _url(self, url: str, kind: Kind, rid: str) -> str:
        extension = posixpath.splitext(urlsplit(url).path)[1]
        if not _EXTENSION.fullmatch(extension):
            extension = ".m3u8" if kind is Kind.PLAYLIST else ""
        return f"{self._proxy.base_url}/{self.token}/{rid}{extension}"

    def close(self) -> None:
        self._proxy._sessions.pop(self.token, None)
        for resource in self._resources.values():
            if resource.prefetched:
                resource.prefetched.cancel()
        self._resources.clear()

    async def reply(self, rid: str, range_header: str | None) -> _Reply:
        resource = self._resources.get(rid)
        if resource is None:
            return _Reply(404, {}, b"")
        if resource.kind is Kind.PLAYLIST:
            return await self._playlist(rid, resource)
        whole = range_header is None or range_header.strip() == "bytes=0-"
        if resource.kind is Kind.SEGMENT and whole:
            download = resource.prefetched
            resource.prefetched = None
            if download is None or download.failed:
                download = self._download(resource.url)
            self._advance(rid)
        else:
            extra = {} if range_header is None else {"Range": range_header}
            download = self._download(resource.url, extra)
        await download.start()
        return _Reply(
            download.status, download.headers, download.body(), [download.cancel]
        )

    def _download(self, url: str, extra: dict[str, str] | None = None) -> _Download:
        headers = self._channel.headers | (extra or {})
        return _Download(self._proxy.client, url, headers)

    async def _playlist(self, rid: str, resource: _Resource) -> _Reply:
        headers = self._channel.headers
        async with self._proxy.client.stream("GET", resource.url, headers=headers) as r:
            body = b""
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > _MAX_PLAYLIST:
                    log.warning("%s: upstream playlist too large", self._channel.slug)
                    return _Reply(502, {}, b"")
            if r.status_code != 200 or not body.startswith(_MAGIC):
                forwarded = {
                    k: v for k, v in r.headers.items() if k in _FORWARDED_HEADERS
                }
                return _Reply(r.status_code, forwarded, body)
            base = str(r.url)
        text = self._rewrite(rid, body.decode(errors="replace"), base)
        if rid in self._position:
            self._advance(self._position[rid])
        return _Reply(
            200, {"content-type": "application/vnd.apple.mpegurl"}, text.encode()
        )

    def _rewrite(self, rid: str, text: str, base: str) -> str:
        master = "#EXT-X-STREAM-INF:" in text
        segments = []
        byterange = False
        out = []
        for raw in text.splitlines():
            line = raw.strip()
            if line.startswith("#"):
                if line.startswith("#EXT-X-BYTERANGE:"):
                    byterange = True
                kind = Kind.PLAYLIST if line.startswith(_PLAYLIST_TAGS) else Kind.OTHER
                out.append(
                    _URI_ATTRIBUTE.sub(
                        lambda m, kind=kind: f'URI="{self._local(base, m[1], kind)}"',
                        line,
                    )
                )
            elif line:
                if master:
                    kind = Kind.PLAYLIST
                else:
                    kind = Kind.OTHER if byterange else Kind.SEGMENT
                url = urljoin(base, line)
                if urlsplit(url).scheme in ("http", "https"):
                    child = self._register(url, kind)
                    if kind is Kind.SEGMENT:
                        segments.append(child)
                        self._parent[child] = rid
                    line = self._url(url, kind, child)
                byterange = False
                out.append(line)
            else:
                out.append(line)
        if not master:
            self._order[rid] = segments
        return "\n".join(out) + "\n"

    def _local(self, base: str, uri: str, kind: Kind) -> str:
        url = urljoin(base, uri)
        if urlsplit(url).scheme not in ("http", "https"):
            return uri
        return self.register(url, kind)

    def _advance(self, segment_id: str) -> None:
        """Record ffmpeg's position and prefetch the segments after it."""
        playlist = self._parent.get(segment_id)
        if playlist is None:
            return
        self._position[playlist] = segment_id
        order = self._order.get(playlist, [])
        try:
            index = order.index(segment_id)
        except ValueError:
            return
        # ffmpeg skips segments that expire from the live window, and those
        # downloads would otherwise stay in memory until the run ends.
        for passed in order[:index]:
            if (resource := self._resources.get(passed)) and resource.prefetched:
                resource.prefetched.cancel()
                resource.prefetched = None
        ahead = order[index + 1 : index + 1 + self._proxy.prefetch]
        for upcoming in ahead:
            resource = self._resources.get(upcoming)
            if resource and resource.prefetched is None:
                resource.prefetched = self._download(resource.url)

    def _forget(self, rid: str, resource: _Resource) -> None:
        if resource.prefetched:
            resource.prefetched.cancel()
        self._ids.pop(resource.url, None)
        self._parent.pop(rid, None)
        self._order.pop(rid, None)
        self._position.pop(rid, None)


class UpstreamProxy:
    def __init__(self, settings: Settings) -> None:
        self.prefetch = settings.prefetch_segments
        self._timeout = settings.stall_timeout
        self.client: httpx.AsyncClient
        self.base_url = ""
        self._sessions: dict[str, ProxySession] = {}
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self.client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=self._timeout,
            # Connections idle between segments, and reopening one is the
            # cost the proxy exists to avoid.
            limits=httpx.Limits(keepalive_expiry=60),
        )
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        for session in list(self._sessions.values()):
            session.close()
        if self._server:
            self._server.close()
            for writer in list(self._writers):
                writer.close()
            await self._server.wait_closed()
        await self.client.aclose()

    def open(self, channel: Channel) -> ProxySession:
        token = secrets.token_urlsafe(12)
        session = ProxySession(self, channel, token)
        self._sessions[token] = session
        return session

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.add(writer)
        reply = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            request, *header_lines = head.decode("latin-1").split("\r\n")
            method, target, _ = request.split(" ", 2)
            headers = {}
            for line in header_lines:
                name, _, value = line.partition(":")
                headers[name.strip().lower()] = value.strip()
            reply = await self._reply(method, target, headers.get("range"))
            await self._send(writer, reply)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        except (TimeoutError, ConnectionError):
            pass
        except httpx.HTTPError as e:
            log.warning("upstream fetch failed: %s", type(e).__name__)
            if reply is None:
                with contextlib.suppress(ConnectionError):
                    await self._send(writer, _Reply(502, {}, b""))
        finally:
            if reply:
                for callback in reply.on_close:
                    callback()
            self._writers.discard(writer)
            writer.close()

    async def _reply(
        self, method: str, target: str, range_header: str | None
    ) -> _Reply:
        if method != "GET":
            return _Reply(405, {}, b"")
        token, _, name = target.lstrip("/").partition("/")
        session = self._sessions.get(token)
        if session is None:
            return _Reply(404, {}, b"")
        return await session.reply(name.split(".", 1)[0], range_header)

    async def _send(self, writer: asyncio.StreamWriter, reply: _Reply) -> None:
        lines = [
            f"HTTP/1.1 {reply.status} {_reason(reply.status)}",
            "Connection: close",
        ]
        lines += [f"{k}: {v}" for k, v in reply.headers.items()]
        if isinstance(reply.body, bytes):
            lines.append(f"Content-Length: {len(reply.body)}")
        else:
            # Without a length or chunked framing, ffmpeg 7 treats the end of
            # the body as a premature end of stream.
            lines.append("Transfer-Encoding: chunked")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        if isinstance(reply.body, bytes):
            writer.write(reply.body)
        else:
            async for chunk in reply.body:
                if chunk:
                    writer.write(b"%x\r\n%b\r\n" % (len(chunk), chunk))
                    await writer.drain()
            writer.write(b"0\r\n\r\n")
        await writer.drain()


def _reason(status: int) -> str:
    try:
        return httpx.codes(status).phrase
    except ValueError:
        return ""
