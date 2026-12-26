"""End-to-end tests against real ffmpeg and a local upstream."""

import asyncio
import os
import re
import signal
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from tv_relay.app import create_app
from tv_relay.channels import Channel
from tv_relay.config import Settings
from tv_relay.s3 import UploadError


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    subprocess.run(
        "ffmpeg -v error -f lavfi -i testsrc=size=320x180:rate=25 -f lavfi -i sine"
        " -t 60 -c:v libx264 -preset ultrafast -g 25 -c:a aac -f mpegts".split()
        + [d / "src.ts"],
        check=True,
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", d / "src.ts", "-c", "copy", "-hls_time", "6"]
        + ["-hls_list_size", "0", d / "src.m3u8"],
        check=True,
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", d / "src.ts", "-c", "copy", "-an"]
        + [d / "silent.ts"],
        check=True,
    )
    (d / "m").mkdir()
    media_lines = (d / "src.m3u8").read_text().splitlines()
    (d / "m" / "v.m3u8").write_text(
        "\n".join(x if x.startswith("#") else f"../{x}" for x in media_lines)
    )
    (d / "m" / "master.m3u8").write_text(
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1000,CODECS="avc1.42c00d,mp4a.40.2"\n../404\n'
        "#EXT-X-STREAM-INF:BANDWIDTH=2000\nv.m3u8\n"
    )
    return d


@pytest.fixture
def upstream(media):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.strip("/")
            hits.append(name)
            if name.isdigit():
                self.send_error(int(name))
                return
            if name == "moved":
                self.send_response(302)
                self.send_header("Location", "/m/master.m3u8")
                self.end_headers()
                return
            if name == "hang":
                time.sleep(5)
                return
            self.send_response(200)
            self.end_headers()
            try:
                self.wfile.write((media / name).read_bytes())
            except OSError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


@asynccontextmanager
async def running(tmp_path, base, **overrides):
    paths = {"ts": "src.ts", "hls": "src.m3u8", "gone": "404", "busy": "503"}
    paths |= {"hang": "hang", "master": "moved", "silent": "silent.ts"}
    channels = [Channel(s, s, "logo", f"{base}/{p}") for s, p in paths.items()]
    defaults = {"base_url": "http://test", "backoff_initial": 0.05}
    settings = Settings(segment_dir=tmp_path, **defaults | overrides)
    app = create_app(settings, channels)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(transport=transport, timeout=20) as client:
            yield client


async def tune(client, slug):
    response = await client.post(f"http://test/channels/{slug}/tune")
    assert response.status_code == 201
    return response.json()["url"]


def probe(data):
    """Return the codec and channel count of each stream."""
    command = ["ffprobe", "-v", "error", "-of", "csv=p=0"]
    command += ["-show_entries", "stream=codec_name,channels", "-"]
    result = subprocess.run(command, input=data, capture_output=True, check=True)
    return set(result.stdout.decode().split())


def pid(tmp_path, slug="ts"):
    return int((tmp_path / slug / "ffmpeg.pid").read_text())


async def until(predicate, timeout=10):
    async with asyncio.timeout(timeout):
        while not await predicate():
            await asyncio.sleep(0.1)


@pytest.mark.parametrize("slug", ["ts", "hls"])
async def test_tune_and_fetch(tmp_path, upstream, slug):
    async with running(tmp_path, upstream[0]) as client:
        listing = (await client.get("http://test/channels")).json()
        assert set(listing[0]) == {"slug", "name", "logo"}
        url = await tune(client, slug)
        started = time.monotonic()
        r = await client.get(url, headers={"Origin": "http://x"})
        assert r.status_code == 200 and time.monotonic() - started < 3
        assert r.headers["access-control-allow-origin"] == "*"
        name = [x for x in r.text.splitlines() if not x.startswith("#")][0]
        data = (await client.get(url.replace("index.m3u8", name))).content
        assert data[0] == 0x47
        bad = await client.get(url.replace("index.m3u8", "ffmpeg.pid"))
        assert bad.status_code == 404
        running_pid = pid(tmp_path, slug)
    with pytest.raises(ProcessLookupError):
        os.kill(running_pid, 0)
    assert not list((tmp_path / slug).glob("run*"))


@pytest.mark.parametrize(("bitrate", "expected"), [(None, "aac,1"), (32_000, "aac,2")])
async def test_audio_only(tmp_path, upstream, bitrate, expected):
    async with running(tmp_path, upstream[0], audio_bitrate=bitrate) as client:
        tuned = (await client.post("http://test/channels/ts/tune")).json()
        urls = tuned["url"], tuned["audio_url"]
        rs = await asyncio.gather(*(client.get(u) for u in urls))
        assert [r.status_code for r in rs] == [200, 200]
        # Both streams come from one upstream fetch, after the master playlist check.
        assert upstream[1] == ["src.ts", "src.ts"]
        video, audio = [
            (await client.get(u.rsplit("/", 1)[0] + "/" + entries(r.text)[0])).content
            for u, r in zip(urls, rs, strict=True)
        ]
        assert len(probe(video)) == 2 and probe(audio) == {expected}
    assert not list((tmp_path / "ts").glob("run*"))


async def test_no_audio_leaves_video_working(tmp_path, upstream):
    async with running(tmp_path, upstream[0], max_failures=1) as client:
        tuned = (await client.post("http://test/channels/silent/tune")).json()
        urls = tuned["url"], tuned["audio_url"]
        video, audio = await asyncio.gather(*(client.get(u) for u in urls))
        assert video.status_code == 200 and "DISCONTINUITY\n" not in video.text
        assert audio.status_code == 404
        assert audio.json()["detail"] == "channel has no audio"


async def test_pages(tmp_path, upstream):
    async with running(tmp_path, upstream[0]) as client:
        for path in ("/", "/watch/ts"):
            r = await client.get(f"http://test{path}")
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/html")
            assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', r.text)
            assert assets
            for asset in assets:
                assert (await client.get(f"http://test{asset}")).status_code == 200
        assert (await client.get("http://test/watch/nope")).status_code == 404
        assert not upstream[1]


async def test_short_code_redirects_to_stream(tmp_path, upstream):
    async with running(tmp_path, upstream[0], short_code_max_failures=1) as client:
        code_path = "http://test/channels/{}/code"
        assert (await client.post(code_path.format("nope"))).status_code == 404
        r = await client.post(code_path.format("ts"))
        assert r.status_code == 200 and 0 < r.json()["rotates_in"] <= 60
        url = r.json()["url"]
        assert re.fullmatch(r"http://test/s/\d{6}", url)
        assert not upstream[1]
        r = await client.get(url)
        assert r.status_code == 302 and r.headers["cache-control"] == "no-store"
        assert (await client.get(r.headers["location"])).status_code == 200
        audio_url = (await client.post(code_path.format("ts"))).json()["audio_url"]
        assert audio_url == f"{url}/audio"
        r = await client.get(audio_url)
        assert r.status_code == 302 and r.headers["location"].endswith("/audio.m3u8")
        assert (await client.get(r.headers["location"])).status_code == 200
        wrong = f"http://test/s/{(int(url[-6:]) + 1) % 10**6:06d}"
        assert (await client.get(wrong)).status_code == 404
        r = await client.get(url)
        assert r.status_code == 429 and 0 < int(r.headers["retry-after"]) <= 60


async def test_sessions_share_process(tmp_path, upstream):
    async with running(tmp_path, upstream[0]) as client:
        urls = [await tune(client, "ts") for _ in range(3)]
        rs = await asyncio.gather(*(client.get(u) for u in urls))
        assert {r.status_code for r in rs} == {200} and len(set(urls)) == 3
        # One request checks for a master playlist, the other is ffmpeg's.
        assert upstream[1] == ["src.ts", "src.ts"]


async def test_crash_continues_playlist(tmp_path, upstream):
    async with running(tmp_path, upstream[0]) as client:
        url = await tune(client, "ts")
        before = (await client.get(url)).text.splitlines()
        os.kill(pid(tmp_path), signal.SIGKILL)

        async def resumed():
            r = await client.get(url)
            assert r.status_code == 200
            return "#EXT-X-DISCONTINUITY" in r.text.splitlines()

        await until(resumed)
        after = (await client.get(url)).text
        assert before[-1] in after and "ENDLIST" not in after


async def test_stall_restarts_then_fails(tmp_path, upstream):
    settings = {"stall_timeout": 0.5, "max_failures": 2}
    async with running(tmp_path, upstream[0], **settings) as client:
        r = await client.get(await tune(client, "hang"))
        assert r.status_code == 502 and upstream[1].count("hang") >= 2


async def test_frozen_ffmpeg_is_restarted(tmp_path, upstream):
    async with running(tmp_path, upstream[0], stall_timeout=4) as client:
        url = await tune(client, "ts")
        await client.get(url)
        first = pid(tmp_path)
        os.kill(first, signal.SIGSTOP)

        async def resumed():
            return "#EXT-X-DISCONTINUITY" in (await client.get(url)).text.splitlines()

        await until(resumed, 20)
        assert pid(tmp_path) != first


async def test_fatal_error_and_retry(tmp_path, upstream):
    async with running(tmp_path, upstream[0]) as client:
        url = await tune(client, "gone")
        r = await client.get(url)
        assert r.status_code == 502
        assert r.json()["detail"] == "upstream returned HTTP 404"
        count = len(upstream[1])
        assert (await client.get(url)).status_code == 502
        assert len(upstream[1]) == count
        await tune(client, "gone")
        await client.get(url)
        assert len(upstream[1]) > count


async def test_recoverable_errors_become_fatal(tmp_path, upstream):
    async with running(tmp_path, upstream[0], max_failures=3) as client:
        r = await client.get(await tune(client, "busy"))
        assert r.status_code == 502 and r.json()["detail"] == "upstream unavailable"
        assert upstream[1].count("503") == 2 * 3


async def test_missing_ffmpeg_is_fatal(tmp_path, upstream):
    async with running(tmp_path, upstream[0], ffmpeg_path="/no/ffmpeg") as client:
        assert (await client.get(await tune(client, "ts"))).status_code == 502


async def test_idle_stop_then_resume(tmp_path, upstream):
    async with running(tmp_path, upstream[0], channel_idle_timeout=1.5) as client:
        url = await tune(client, "ts")
        assert (await client.get(url)).status_code == 200

        async def stopped():
            return not (tmp_path / "ts" / "ffmpeg.pid").exists()

        await until(stopped)
        assert not list((tmp_path / "ts").glob("run*"))
        r = await client.get(url)
        assert r.status_code == 200 and "#EXT-X-MEDIA-SEQUENCE:0\n" not in r.text


async def test_expired_session(tmp_path, upstream):
    async with running(tmp_path, upstream[0], session_ttl=0.1) as client:
        url = await tune(client, "ts")
        await asyncio.sleep(0.2)
        assert (await client.get(url)).status_code == 404


async def test_not_ready(tmp_path, upstream):
    async with running(tmp_path, upstream[0], playlist_wait=0.2) as client:
        r = await client.get(await tune(client, "hang"))
        assert r.status_code == 503 and "retry-after" in r.headers


async def test_second_server_rejected(tmp_path, upstream):
    async with running(tmp_path, upstream[0]):
        with pytest.raises(RuntimeError, match="in use"):
            async with running(tmp_path, upstream[0]):
                pass


async def test_leftover_process_killed(tmp_path, upstream):
    d = tmp_path / "ts"
    d.mkdir()
    (d / "run9-0.ts").touch()
    command = ["python3", "-c", "import time; time.sleep(60)", f"{d.resolve()}/run9"]
    leftover = subprocess.Popen(command)
    (d / "ffmpeg.pid").write_text(str(leftover.pid))
    async with running(tmp_path, upstream[0]):
        assert leftover.wait(5) == -signal.SIGKILL
        assert not (d / "run9-0.ts").exists()


@pytest.mark.parametrize(("limit", "status"), [(None, 200), (1500, 502)])
async def test_master_playlist_uses_one_variant(tmp_path, upstream, limit, status):
    async with running(tmp_path, upstream[0], max_bandwidth=limit) as client:
        r = await client.get(await tune(client, "master"))
        assert r.status_code == status
        hits = upstream[1]
        assert hits[:2] == ["moved", "m/master.m3u8"]
        assert ("m/v.m3u8" in hits) != ("404" in hits)
        if status == 502:
            assert r.json()["detail"] == "upstream returned HTTP 404"


class FakeUploader:
    def __init__(self, settings):
        self.keys = []
        self.fail = False
        self.available = True

    async def start(self):
        pass

    async def stop(self):
        pass

    async def put(self, key, path):
        assert path.stat().st_size > 0
        if self.fail:
            raise UploadError("down")
        self.keys.append(key)
        return f"https://cdn.test/{key}"


@pytest.fixture
def uploader(monkeypatch):
    fake = FakeUploader(None)
    monkeypatch.setattr("tv_relay.app.S3Uploader", lambda settings: fake)
    return fake


S3 = {
    "s3_endpoint": "https://storage.test/",
    "s3_access_key_id": "key",
    "s3_secret_access_key": "secret",
    "s3_bucket": "bucket",
    "s3_public_url": "https://cdn.test",
}


def entries(playlist):
    return [x for x in playlist.splitlines() if x and not x.startswith("#")]


async def test_uploaded_segments_listed_in_order(tmp_path, upstream, uploader):
    async with running(tmp_path, upstream[0], **S3) as client:
        url = await tune(client, "ts")
        assert (await client.get(url)).status_code == 200

        async def several():
            return len(entries((await client.get(url)).text)) >= 3

        await until(several)
        listed = entries((await client.get(url)).text)
        prefix = uploader.keys[0].rsplit("/", 1)[0]
        assert prefix.startswith("ts/") and len(prefix) > len("ts/") + 16
        assert listed == [f"https://cdn.test/{k}" for k in uploader.keys[: len(listed)]]
        assert [k.rsplit("/", 1)[1] for k in uploader.keys[:3]] == [
            "run1-0.ts",
            "run1-1.ts",
            "run1-2.ts",
        ]
        assert not (tmp_path / "ts" / "run1-0.ts").exists()
        local = await client.get(url.replace("index.m3u8", "run1-0.ts"))
        assert local.status_code == 404
        audio = await client.get(url.replace("index.m3u8", "audio.m3u8"))
        assert entries(audio.text)[0] == "run1-audio-0.ts"
        assert not any("audio" in k for k in uploader.keys)


@pytest.mark.parametrize("cause", ["failure", "breaker"])
async def test_segments_served_locally_without_upload(
    tmp_path, upstream, uploader, cause
):
    uploader.fail = cause == "failure"
    uploader.available = cause != "breaker"
    async with running(tmp_path, upstream[0], **S3) as client:
        url = await tune(client, "ts")
        name = entries((await client.get(url)).text)[0]
        assert name == "run1-0.ts"
        data = (await client.get(url.replace("index.m3u8", name))).content
        assert data[0] == 0x47
    assert uploader.keys == []
