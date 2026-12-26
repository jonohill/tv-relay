import asyncio
import fcntl
import math
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .channels import Channel, load_channels
from .config import Settings
from .proxy import UpstreamProxy
from .relay import ChannelError, ChannelRelay, NoAudioError
from .s3 import S3Uploader
from .sessions import SessionStore
from .shortcodes import ShortCodes, TooManyFailures

_STATIC = Path(__file__).parent / "static"


class ChannelOut(BaseModel):
    slug: str
    name: str
    logo: str


class TuneOut(BaseModel):
    url: str
    audio_url: str
    """Audio-only stream. Responds with 404 if the channel has no audio."""


class CodeOut(BaseModel):
    url: str
    audio_url: str
    rotates_in: float
    """Seconds until a new code replaces this one."""


def create_app(
    settings: Settings | None = None, channels: Sequence[Channel] | None = None
) -> FastAPI:
    settings = settings or Settings()
    if channels is None:
        channels = load_channels(settings.channels_file)
    proxy = UpstreamProxy(settings) if settings.upstream_proxy else None
    uploader = S3Uploader(settings) if settings.s3_enabled else None
    relays = {c.slug: ChannelRelay(c, settings, proxy, uploader) for c in channels}
    sessions = SessionStore(settings.session_ttl)
    codes = ShortCodes(settings.short_code_rotation, settings.short_code_max_failures)
    base_url = settings.base_url.rstrip("/")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.segment_dir.mkdir(parents=True, exist_ok=True)
        with (settings.segment_dir / ".lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise RuntimeError(
                    f"{settings.segment_dir} is in use by another server"
                ) from e
            for relay in relays.values():
                relay.prepare()
            if proxy:
                await proxy.start()
            if uploader:
                await uploader.start()
            try:
                yield
            finally:
                await asyncio.gather(*(r.close() for r in relays.values()))
                if uploader:
                    await uploader.stop()
                if proxy:
                    await proxy.stop()

    app = FastAPI(title="tv-relay", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
    )

    def poll(token: str) -> ChannelRelay:
        slug = sessions.poll(token)
        if slug is None:
            raise HTTPException(404, "unknown or expired session")
        relay = relays[slug]
        relay.poll()
        return relay

    def open_session(slug: str) -> TuneOut:
        relays[slug].tune()
        stream = f"{base_url}/stream/{sessions.create(slug)}"
        return TuneOut(url=f"{stream}/index.m3u8", audio_url=f"{stream}/audio.m3u8")

    def follow_code(code: str) -> TuneOut:
        try:
            slug = codes.lookup(code)
        except TooManyFailures as e:
            headers = {"Retry-After": str(math.ceil(e.retry_after))}
            raise HTTPException(429, str(e), headers) from e
        if slug is None:
            raise HTTPException(404, "unknown or expired code")
        return open_session(slug)

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, 302, headers={"Cache-Control": "no-store"})

    async def render_playlist(token: str, audio_only: bool) -> Response:
        relay = poll(token)
        try:
            text = await relay.playlist(audio_only)
        except NoAudioError as e:
            raise HTTPException(404, str(e)) from e
        except ChannelError as e:
            raise HTTPException(502, str(e)) from e
        if text is None:
            raise HTTPException(503, "stream not ready", {"Retry-After": "2"})
        return Response(
            text,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    app.mount("/static", StaticFiles(directory=_STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(_STATIC / "index.html")

    @app.get("/watch/{slug}", include_in_schema=False)
    async def watch(slug: str) -> FileResponse:
        if slug not in relays:
            raise HTTPException(404, "unknown channel")
        return FileResponse(_STATIC / "watch.html")

    @app.get("/channels")
    async def list_channels() -> list[ChannelOut]:
        return [ChannelOut(slug=c.slug, name=c.name, logo=c.logo) for c in channels]

    @app.post("/channels/{slug}/tune", status_code=201)
    async def tune(slug: str) -> TuneOut:
        if slug not in relays:
            raise HTTPException(404, "unknown channel")
        return open_session(slug)

    @app.post("/channels/{slug}/code")
    async def short_code(slug: str) -> CodeOut:
        if slug not in relays:
            raise HTTPException(404, "unknown channel")
        code, rotates_in = codes.issue(slug)
        url = f"{base_url}/s/{code}"
        return CodeOut(url=url, audio_url=f"{url}/audio", rotates_in=rotates_in)

    @app.get("/s/{code}")
    async def stream_from_code(code: str) -> RedirectResponse:
        return redirect(follow_code(code).url)

    @app.get("/s/{code}/audio")
    async def audio_from_code(code: str) -> RedirectResponse:
        return redirect(follow_code(code).audio_url)

    @app.get("/stream/{token}/index.m3u8")
    async def playlist(token: str) -> Response:
        return await render_playlist(token, audio_only=False)

    @app.get("/stream/{token}/audio.m3u8")
    async def audio_playlist(token: str) -> Response:
        return await render_playlist(token, audio_only=True)

    @app.get("/stream/{token}/{name}")
    async def segment(token: str, name: str) -> FileResponse:
        path = poll(token).segment(name)
        if path is None or not path.exists():
            raise HTTPException(404, "unknown segment")
        return FileResponse(path, media_type="video/mp2t")

    return app
