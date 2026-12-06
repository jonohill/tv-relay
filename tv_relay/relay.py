import asyncio
import logging
import os
import re
import secrets
import signal
import subprocess
import time
from collections import deque
from pathlib import Path

from .channels import Channel
from .config import Settings
from .ffmpeg import build_command, fatal_reason
from .playlist import Timeline, parse_segments
from .proxy import Kind, UpstreamProxy
from .s3 import S3Uploader, UploadError
from .upstream import resolve_input

log = logging.getLogger("uvicorn.error")

_RUN_FILE = re.compile(r"run\d+(-\d+\.ts|\.m3u8)(\.tmp)?")


class ChannelError(Exception):
    """A fatal channel error. The message is safe to show to clients."""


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
        self._timeline = Timeline(
            self._dir,
            settings.playlist_size,
            settings.retained_segments,
            settings.segment_time,
        )
        self._task: asyncio.Task | None = None
        self._changed = asyncio.Condition()
        self._error: str | None = None
        self._last_poll = 0.0
        self._run = 0
        self._key_prefix = ""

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
            self._task = asyncio.create_task(self._supervise())

    async def playlist(self) -> str | None:
        """Return the playlist, or None if no segment arrives in time."""
        try:
            async with asyncio.timeout(self._settings.playlist_wait):
                async with self._changed:
                    await self._changed.wait_for(
                        lambda: self._timeline.ready or self._error is not None
                    )
        except TimeoutError:
            return None
        if self._error is not None:
            raise ChannelError(self._error)
        return self._timeline.render() if self._timeline.ready else None

    def segment(self, name: str) -> Path | None:
        return self._timeline.path(name)

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._timeline.clear()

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
        self._timeline.clear()
        if self._error is not None:
            await self._notify()

    async def _run_until_idle(self) -> None:
        failures = 0
        while not self._idle:
            produced, stderr = await self._run_once()
            if self._idle:
                continue
            if produced:
                failures = 0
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
        self._timeline.begin_run()
        playlist = self._dir / f"run{self._run}.m3u8"
        pattern = self._dir / f"run{self._run}-%d.ts"
        command = build_command(self._settings, self.channel, url, playlist, pattern)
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
        seen: set[str] = set()
        try:
            self._pid_file.write_text(str(process.pid))
            log.info("%s: started ffmpeg pid %d", self.channel.slug, process.pid)
            await self._watch(process, playlist, seen)
            await self._stop(process)
            await drain
            await self._collect(playlist, seen)
        finally:
            await self._stop(process)
            drain.cancel()
            self._pid_file.unlink(missing_ok=True)
            self._remove_unused(self._run)
        log.info("%s: ffmpeg exited %s", self.channel.slug, process.returncode)
        return bool(seen), list(stderr)

    async def _watch(
        self, process: asyncio.subprocess.Process, playlist: Path, seen: set[str]
    ) -> None:
        last_segment = time.monotonic()
        modified = None
        while process.returncode is None and not self._idle:
            mtime = playlist.stat().st_mtime_ns if playlist.exists() else None
            if mtime != modified:
                modified = mtime
                if await self._collect(playlist, seen):
                    last_segment = time.monotonic()
            if time.monotonic() - last_segment > self._settings.stall_timeout:
                log.warning("%s: ffmpeg stalled", self.channel.slug)
                return
            await asyncio.sleep(self._settings.poll_interval)

    async def _collect(self, playlist: Path, seen: set[str]) -> bool:
        try:
            entries = parse_segments(playlist.read_text())
        except FileNotFoundError:
            return False
        fresh = [(name, duration) for name, duration in entries if name not in seen]
        for name, duration in fresh:
            seen.add(name)
            self._timeline.append(name, duration, await self._upload(name))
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
        """Remove a run's playlist and any segments that never reached the timeline."""
        for path in self._dir.glob(f"run{run}[.-]*"):
            if self._timeline.path(path.name) is None:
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
