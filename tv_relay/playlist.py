import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Segment:
    name: str
    duration: float
    discontinuity: bool = False
    uri: str | None = None
    """Absolute URL of a copy stored elsewhere. None means the relay serves it."""


def parse_segments(text: str) -> list[tuple[str, float]]:
    """Return (filename, duration) for each complete entry in an ffmpeg playlist."""
    result = []
    duration = None
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            duration = float(line.removeprefix("#EXTINF:").split(",")[0])
        elif line and not line.startswith("#") and duration is not None:
            result.append((Path(line).name, duration))
            duration = None
    return result


class Timeline:
    """A channel's segments, with sequence numbers that only increase."""

    def __init__(self, directory: Path, size: int, retained: int, target: float):
        self._dir = directory
        self._size = size
        self._retained = retained
        self._target = math.ceil(target)
        self._listed: list[Segment] = []
        self._unlisted: list[Segment] = []
        self._media_sequence = 0
        self._discontinuity_sequence = 0
        self._started = False
        self._break_pending = False

    @property
    def ready(self) -> bool:
        return bool(self._listed)

    def begin_run(self) -> None:
        self._break_pending = self._started

    def append(self, name: str, duration: float, uri: str | None = None) -> None:
        self._listed.append(Segment(name, duration, self._break_pending, uri))
        self._started = True
        self._break_pending = False
        # HLS requires every EXTINF, rounded, to be at most the target duration.
        self._target = max(self._target, math.floor(duration + 0.5))
        while len(self._listed) > self._size:
            self._unlist()
        while len(self._unlisted) > self._retained:
            self._delete(self._unlisted.pop(0))

    def clear(self) -> None:
        while self._listed:
            self._unlist()
        for segment in self._unlisted:
            self._delete(segment)
        self._unlisted.clear()

    def path(self, name: str) -> Path | None:
        """Return the local file for a segment the relay serves, or None."""
        segments = (*self._listed, *self._unlisted)
        if any(s.name == name and s.uri is None for s in segments):
            return self._dir / name
        return None

    def render(self) -> str:
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{self._target}",
            f"#EXT-X-MEDIA-SEQUENCE:{self._media_sequence}",
            f"#EXT-X-DISCONTINUITY-SEQUENCE:{self._discontinuity_sequence}",
        ]
        for segment in self._listed:
            if segment.discontinuity:
                lines.append("#EXT-X-DISCONTINUITY")
            lines += [f"#EXTINF:{segment.duration:.6f},", segment.uri or segment.name]
        return "\n".join(lines) + "\n"

    def _unlist(self) -> None:
        segment = self._listed.pop(0)
        self._media_sequence += 1
        self._discontinuity_sequence += segment.discontinuity
        self._unlisted.append(segment)

    def _delete(self, segment: Segment) -> None:
        if segment.uri is None:
            (self._dir / segment.name).unlink(missing_ok=True)
