import asyncio
import logging
import os
import re
import secrets
import signal
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .channels import Channel
from .config import Settings
from .ffmpeg import HlsOutput, build_command, fatal_reason, missing_stream
from .playlist import Timeline, parse_segments
from .proxy import Kind, UpstreamProxy
from .s3 import S3Uploader, UploadError
from .upstream import resolve_input

log = logging.getLogger("uvicorn.error")

_RUN_FILE = re.compile(r"run\d+(-audio)?(-\d+\.ts|\.m3u8)(\.tmp)?")


class ChannelError(Exception):
    """A fatal channel error. The message is safe to show to clients."""


class NoAudioError(Exception):
    """The channel is working, but has no audio to serve on its own."""


@dataclass
class _RunOutput:
    """One playlist that an ffmpeg run writes, and the timeline it feeds."""

    files: HlsOutput
    timeline: Timeline
    upload: bool
    seen: set[str] = field(default_factory=set)
    modified: int | None = None


class ChannelRelay:
    def __init__(
        self,
        channel: Channel,
        settings: Settings,
        proxy: UpstreamProxy | None = None,
        uploader: S3Uploader | None = None,
    ):
        self.channel = channel
        self._settings = settings
        self._proxy = proxy
        self._uploader = uploader
        self._dir = (settings.segment_dir / channel.slug).resolve()
        self._pid_file = self._dir / "ffmpeg.pid"
        self._main = self._new_timeline()
        # Audio is cut at different times to video, so it needs its own timeline.
        self._audio = self._new_timeline()
        self._has_audio = True
        self._task: asyncio.Task | None = None
        self._changed = asyncio.Condition()
        self._error: str | None = None
        self._last_poll = 0.0
        self._run = 0
        self._key_prefix = ""

    def _new_timeline(self) -> Timeline:
        return Timeline(
            self._dir,
            self._settings.playlist_size,
            self._settings.retained_segments,
            self._settings.segment_time,
        )

    def prepare(self) -> None:
        """Remove processes and files left by a previous server."""
        self._dir.mkdir(parents=True, exist_ok=True)
        self._kill_leftover()
        self._pid_file.unlink(missing_ok=True)
        for path in self._dir.iterdir():
            if _RUN_FILE.fullmatch(path.name):
                path.unlink()

    def tune(self) -> None:
        self._error = None
        self.poll()

    def poll(self) -> None:
        self._last_poll = time.monotonic()
        if self._error is None and (self._task is None or self._task.done()):
            self._has_audio = True
            self._task = asyncio.create_task(self._supervise())

    async def playlist(self, audio_only: bool = False) -> str | None:
        """Return the playlist, or None if no segment arrives in time."""
        timeline = self._audio if audio_only else self._main
        try:
            async with asyncio.timeout(self._settings.playlist_wait):
                async with self._changed:
                    await self._changed.wait_for(
                        lambda: (
                            timeline.ready
                            or self._error is not None
                            or (audio_only and not self._has_audio)
                        )
                    )
        except TimeoutError:
            return None
        if self._error is not None:
            raise ChannelError(self._error)
        if audio_only and not self._has_audio:
            raise NoAudioError("channel has no audio")
        return timeline.render() if timeline.ready else None

    def segment(self, name: str) -> Path | None:
        return self._main.path(name) or self._audio.path(name)

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._clear()

    def _clear(self) -> None:
        self._main.clear()
        self._audio.clear()

    @property
    def _idle(self) -> bool:
        elapsed = time.monotonic() - self._last_poll
        return elapsed > self._settings.channel_idle_timeout

    async def _supervise(self) -> None:
        try:
            await self._run_until_idle()
        except ChannelError as e:
            log.error("%s: fatal: %s", self.channel.slug, e)
            self._error = str(e)
        except Exception:
            log.exception("%s: supervisor failed", self.channel.slug)
            self._error = "internal error"
        self._clear()
        if self._error is not None:
            await self._notify()

    async def _run_until_idle(self) -> None:
        failures = 0
        while not self._idle:
            produced, stderr = await self._run_once()
            if self._idle:
                continue
            if not produced and self._has_audio and missing_stream(stderr):
                log.info("%s: no audio, so no audio-only stream", self.channel.slug)
                self._has_audio = False
                await self._notify()
                continue
            if produced:
                failures = 0
                # A probe can miss audio, so look for it again.
                self._has_audio = True
            else:
                if reason := fatal_reason(stderr):
                    raise ChannelError(reason)
                failures += 1
                if failures >= self._settings.max_failures:
                    raise ChannelError("upstream unavailable")
            delay = min(
                self._settings.backoff_initial * 2 ** max(failures - 1, 0),
                self._settings.backoff_max,
            )
            log.warning("%s: restarting ffmpeg in %.1fs", self.channel.slug, delay)
            await asyncio.sleep(delay)
        log.info("%s: stopped, no clients", self.channel.slug)

    async def _run_once(self) -> tuple[bool, list[str]]:
        """Run ffmpeg until it exits, stalls or the channel is idle."""
        # Variant URLs can carry per-session tokens, so resolve on every run.
        url, is_hls = await resolve_input(self.channel, self._settings)
        session = self._proxy.open(self.channel) if is_hls and self._proxy else None
        if session:
            url = session.register(url, Kind.PLAYLIST)
        try:
            return await self._run_ffmpeg(url)
        finally:
            if session:
                session.close()

    async def _run_ffmpeg(self, url: str) -> tuple[bool, list[str]]:
        self._run += 1
        # Run numbers restart with the server, and uploaded keys must never repeat.
        self._key_prefix = f"{self.channel.slug}/{secrets.token_urlsafe(16)}"
        main = self._begin_output(self._main, f"run{self._run}", upload=True)
        audio = None
        if self._has_audio:
            name = f"run{self._run}-audio"
            audio = self._begin_output(self._audio, name, upload=False)
        command = build_command(
            self._settings, self.channel, url, main.files, audio and audio.files
        )
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                # Ctrl-C must reach only the server, which then stops ffmpeg itself.
                start_new_session=True,
            )
        except OSError as e:
            log.error("cannot start ffmpeg: %s", e)
            raise ChannelError("ffmpeg could not be started") from e

        stderr: deque[str] = deque(maxlen=50)
        drain = asyncio.create_task(self._drain(process.stderr, stderr))
        try:
            self._pid_file.write_text(str(process.pid))
            log.info("%s: started ffmpeg pid %d", self.channel.slug, process.pid)
            await self._watch(process, main, audio)
            await self._stop(process)
            await drain
            if audio:
                await self._collect(audio)
            await self._collect(main)
        finally:
            await self._stop(process)
            drain.cancel()
            self._pid_file.unlink(missing_ok=True)
            self._remove_unused(self._run)
        log.info("%s: ffmpeg exited %s", self.channel.slug, process.returncode)
        return bool(main.seen), list(stderr)

    def _begin_output(self, timeline: Timeline, name: str, upload: bool) -> _RunOutput:
        timeline.begin_run()
        files = HlsOutput(self._dir / f"{name}.m3u8", self._dir / f"{name}-%d.ts")
        return _RunOutput(files, timeline, upload)

    async def _watch(
        self,
        process: asyncio.subprocess.Process,
        main: _RunOutput,
        audio: _RunOutput | None,
    ) -> None:
        last_segment = time.monotonic()
        while process.returncode is None and not self._idle:
            # Audio goes first because collecting the main output can wait on uploads.
            if audio:
                await self._collect_if_modified(audio)
            if await self._collect_if_modified(main):
                last_segment = time.monotonic()
            if time.monotonic() - last_segment > self._settings.stall_timeout:
                log.warning("%s: ffmpeg stalled", self.channel.slug)
                return
            await asyncio.sleep(self._settings.poll_interval)

    async def _collect_if_modified(self, output: _RunOutput) -> bool:
        playlist = output.files.playlist
        mtime = playlist.stat().st_mtime_ns if playlist.exists() else None
        if mtime == output.modified:
            return False
        output.modified = mtime
        return await self._collect(output)

    async def _collect(self, output: _RunOutput) -> bool:
        """Add new segments to the output's timeline. Return whether there were any."""
        try:
            entries = parse_segments(output.files.playlist.read_text())
        except FileNotFoundError:
            return False
        fresh = [
            (name, duration) for name, duration in entries if name not in output.seen
        ]
        for name, duration in fresh:
            output.seen.add(name)
            uri = await self._upload(name) if output.upload else None
            output.timeline.append(name, duration, uri)
            await self._notify()
        return bool(fresh)

    async def _upload(self, name: str) -> str | None:
        """Upload a segment and return its URL, or None to serve it locally."""
        if self._uploader is None or not self._uploader.available:
            return None
        path = self._dir / name
        try:
            uri = await self._uploader.put(f"{self._key_prefix}/{name}", path)
        except (UploadError, OSError) as e:
            log.warning("%s: serving %s locally: %s", self.channel.slug, name, e)
            return None
        path.unlink(missing_ok=True)
        return uri

    def _remove_unused(self, run: int) -> None:
        """Remove a run's playlist and any segments that never reached a timeline."""
        for path in self._dir.glob(f"run{run}[.-]*"):
            if self.segment(path.name) is None:
                path.unlink(missing_ok=True)

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    async def _drain(self, stream: asyncio.StreamReader, lines: deque[str]) -> None:
        partial = ""
        while data := await stream.read(4096):
            *complete, partial = (partial + data.decode(errors="replace")).split("\n")
            for line in complete:
                lines.append(line)
                log.warning("%s: ffmpeg: %s", self.channel.slug, line)

    async def _stop(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), 3)
            except ProcessLookupError:
                pass
            except TimeoutError:
                process.kill()
        await process.wait()

    def _kill_leftover(self) -> None:
        try:
            pid = int(self._pid_file.read_text())
        except (FileNotFoundError, ValueError):
            return
        # The PID can have been reused by an unrelated process.
        command = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
        ).stdout
        if f"{self._dir}/run" in command:
            log.warning("killing leftover ffmpeg pid %d", pid)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
