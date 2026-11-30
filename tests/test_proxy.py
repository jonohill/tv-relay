import asyncio
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from tv_relay.app import create_app
from tv_relay.channels import Channel
from tv_relay.config import Settings
from tv_relay.proxy import Kind, UpstreamProxy

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="English",URI="audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO="a"
video.m3u8
"""

MEDIA = """#EXTM3U
#EXT-X-TARGETDURATION:2
#EXT-X-KEY:METHOD=AES-128,URI="https://keys.example/k?t=1",IV=0x1
#EXT-X-MAP:URI="init.mp4"
#EXTINF:2.0,
seg0.ts
#EXT-X-BYTERANGE:100@0
#EXTINF:2.0,
whole.ts
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm"
#EXTINF:2.0,
/abs/seg2.ts?x=1
"""


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("aes")
    (d / "enc.key").write_bytes(bytes(range(16)))
    (d / "keyinfo").write_text(f"enc.key\n{d / 'enc.key'}\n")
    subprocess.run(
        "ffmpeg -v error -f lavfi -i testsrc=size=320x180:rate=25 -f lavfi -i sine"
        " -t 30 -c:v libx264 -preset ultrafast -g 25 -c:a aac -f hls -hls_time 2"
        " -hls_list_size 0 -hls_key_info_file".split()
        + [d / "keyinfo", "-hls_segment_filename", d / "seg%d.ts", d / "aes.m3u8"],
        check=True,
    )
    (d / "master.m3u8").write_text(MASTER)
    (d / "video.m3u8").write_text(MEDIA)
    (d / "audio.m3u8").write_text(MEDIA)
    return d


@pytest.fixture
def upstream(media):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            name = self.path.lstrip("/")
            hits.append((name, self.client_address[1]))
            try:
                body = (media / name).read_bytes()
            except OSError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


@pytest.fixture
async def proxy():
    proxy = UpstreamProxy(Settings(prefetch_segments=2))
    await proxy.start()
    yield proxy
    await proxy.stop()


def uris(text):
    lines = text.splitlines()
    found = [x for x in lines if x and not x.startswith("#")]
    return found + [x.split('URI="')[1].split('"')[0] for x in lines if 'URI="' in x]


async def test_playlist_uris_rewritten(proxy, upstream):
    session = proxy.open(Channel("c", "c", "logo", f"{upstream[0]}/master.m3u8"))
    async with httpx.AsyncClient() as client:
        url = session.register(f"{upstream[0]}/master.m3u8", Kind.PLAYLIST)
        master = (await client.get(url)).text
        assert all(u.startswith(proxy.base_url) for u in uris(master))
        assert all(u.endswith(".m3u8") for u in uris(master))
        audio = next(u for u in uris(master) if "#" not in u)
        media = (await client.get(audio)).text
    local = [u for u in uris(media) if u.startswith(proxy.base_url)]
    assert len(local) == 5 and "skd://drm" in uris(media)
    assert {u.rsplit(".", 1)[-1] for u in local} >= {"ts", "mp4"}


async def test_segments_prefetched_over_kept_alive_connections(proxy, upstream, media):
    base, hits = upstream
    session = proxy.open(Channel("c", "c", "logo", f"{base}/aes.m3u8"))
    async with httpx.AsyncClient() as client:
        playlist = (
            await client.get(session.register(f"{base}/aes.m3u8", Kind.PLAYLIST))
        ).text
        segments = [u for u in uris(playlist) if u.endswith(".ts")]
        assert len(segments) == 15
        first = (await client.get(segments[0])).content
        assert first == (media / "seg0.ts").read_bytes()
        await asyncio.sleep(0.5)
        assert {"seg1.ts", "seg2.ts"} <= {name for name, _ in hits}
        assert "seg3.ts" not in {name for name, _ in hits}
        for i, segment in enumerate(segments[1:], 1):
            data = (await client.get(segment)).content
            assert data == (media / f"seg{i}.ts").read_bytes()
    names = [name for name, _ in hits]
    assert all(names.count(f"seg{i}.ts") == 1 for i in range(15))
    # The prefetch window needs up to three parallel connections.
    assert len({port for _, port in hits}) <= 3


async def test_upstream_status_passed_through(proxy, upstream):
    session = proxy.open(Channel("c", "c", "logo", upstream[0]))
    async with httpx.AsyncClient() as client:
        r = await client.get(
            session.register(f"{upstream[0]}/nope.m3u8", Kind.PLAYLIST)
        )
        assert r.status_code == 404
        r = await client.get(f"{proxy.base_url}/{session.token}/unknown.ts")
        assert r.status_code == 404
        session.close()
        r = await client.get(session.register(f"{upstream[0]}/aes.m3u8", Kind.PLAYLIST))
        assert r.status_code == 404


async def test_ffmpeg_relays_encrypted_stream(tmp_path, upstream, caplog):
    base, hits = upstream
    settings = Settings(segment_dir=tmp_path, base_url="http://test")
    app = create_app(settings, [Channel("aes", "aes", "logo", f"{base}/aes.m3u8")])
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(transport=transport, timeout=20) as client:
            tune = await client.post("http://test/channels/aes/tune")
            url = tune.json()["url"]
            r = await client.get(url)
            assert r.status_code == 200
            name = [x for x in r.text.splitlines() if not x.startswith("#")][0]
            data = (await client.get(url.replace("index.m3u8", name))).content
            assert data[0] == 0x47
    assert "enc.key" in {name for name, _ in hits}
    # ffmpeg 7 warns this when it cannot tell where a response body ends.
    assert "prematurely" not in caplog.text
