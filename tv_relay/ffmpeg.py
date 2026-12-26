import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .channels import Channel
from .config import Settings

_HTTP_FATAL = re.compile(r"HTTP error (401|403|404|410)\b")
_CONFIG_FATAL = re.compile(
    r"Unrecognized option|Option not found|Protocol not found"
    r"|Error splitting the argument list|Error parsing options"
)
_NO_STREAM = re.compile(r"Output file.* does not contain any stream")


@dataclass(frozen=True)
class HlsOutput:
    playlist: Path
    segment_pattern: Path


def _hls_arguments(settings: Settings, output: HlsOutput) -> list[str]:
    return [
        *("-sn", "-dn"),
        *("-f", "hls", "-hls_time", str(settings.segment_time)),
        # The server reads this list on a timer, so it must outlast a burst of segments.
        *("-hls_list_size", "100"),
        *("-hls_flags", "temp_file+omit_endlist"),
        *("-hls_segment_filename", str(output.segment_pattern)),
        str(output.playlist),
    ]


def build_command(
    settings: Settings,
    channel: Channel,
    url: str,
    main: HlsOutput,
    audio: HlsOutput | None = None,
) -> list[str]:
    """Return an ffmpeg command. It fails if `audio` is set and the input has none."""
    headers = "".join(f"{k}: {v}\r\n" for k, v in channel.headers.items())
    command = [
        settings.ffmpeg_path,
        *("-nostdin", "-hide_banner", "-nostats", "-loglevel", "warning"),
        *("-probesize", str(settings.probe_size)),
        *("-analyzeduration", str(int(settings.analyze_duration * 1_000_000))),
        *("-rw_timeout", str(int(settings.stall_timeout * 1_000_000))),
        *("-readrate", str(settings.read_rate)),
        *("-readrate_initial_burst", str(settings.initial_burst)),
        *(("-headers", headers) if headers else ()),
        *("-i", url),
        *("-c", "copy", *_hls_arguments(settings, main)),
    ]
    if audio:
        codec = ["-c", "copy"]
        if settings.audio_bitrate is not None:
            codec = ["-c:a", "aac", "-ac", "2", "-b:a", str(settings.audio_bitrate)]
        command += ["-vn", *codec, *_hls_arguments(settings, audio)]
    return command


def missing_stream(stderr: Sequence[str]) -> bool:
    """Return whether ffmpeg gave up because an output had nothing to write."""
    return any(_NO_STREAM.search(line) for line in stderr)


def fatal_reason(stderr: Sequence[str]) -> str | None:
    """Return a client-safe reason if ffmpeg's stderr shows an unrecoverable error."""
    text = "\n".join(stderr)
    # HTTP errors on individual HLS segments are logged too, but are recoverable.
    if "Error opening input" in text and (match := _HTTP_FATAL.search(text)):
        return f"upstream returned HTTP {match[1]}"
    if _CONFIG_FATAL.search(text):
        return "invalid ffmpeg configuration"
    return None
