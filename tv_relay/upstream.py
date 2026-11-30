import asyncio
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urljoin

from .channels import Channel
from .config import Settings

log = logging.getLogger("uvicorn.error")

_ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_MAGIC = b"#EXTM3U"
_MAX_PLAYLIST = 1 << 20


@dataclass(frozen=True)
class Variant:
    uri: str
    bandwidth: int
    resolution: str | None
    separate_audio: bool


def parse_attributes(text: str) -> dict[str, str]:
    return {
        key: value[1:-1] if value.startswith('"') else value
        for key, value in _ATTRIBUTE.findall(text)
    }


def parse_master(text: str, base_url: str) -> list[Variant]:
    """Return the variants of a master playlist, or [] for a media playlist."""
    lines = [line.strip() for line in text.splitlines()]
    # EXT-X-MEDIA tags can appear after the variants that reference them.
    audio_with_uri = set()
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attributes = parse_attributes(line.removeprefix("#EXT-X-MEDIA:"))
            if attributes.get("TYPE") == "AUDIO" and "URI" in attributes:
                audio_with_uri.add(attributes.get("GROUP-ID"))

    variants = []
    pending = None
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = parse_attributes(line.removeprefix("#EXT-X-STREAM-INF:"))
        elif line and not line.startswith("#") and pending is not None:
            try:
                bandwidth = int(pending["BANDWIDTH"])
            except (KeyError, ValueError):
                pending = None
                continue
            variants.append(
                Variant(
                    uri=urljoin(base_url, line),
                    bandwidth=bandwidth,
                    resolution=pending.get("RESOLUTION"),
                    separate_audio=pending.get("AUDIO") in audio_with_uri,
                )
            )
            pending = None
    return variants


def choose_variant(variants: list[Variant], max_bandwidth: int | None) -> Variant:
    """Return the highest bandwidth within the limit, else the lowest overall."""
    allowed = [
        v for v in variants if max_bandwidth is None or v.bandwidth <= max_bandwidth
    ]
    if allowed:
        return max(allowed, key=lambda v: v.bandwidth)
    return min(variants, key=lambda v: v.bandwidth)


def _fetch_playlist(
    url: str, headers: dict[str, str], timeout: float
) -> tuple[str, str] | None:
    """Return (final URL, body), or None if the response is not a playlist."""
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        # The URL can point at a media stream, which must not be downloaded.
        if response.read(len(_MAGIC)) != _MAGIC:
            return None
        body = _MAGIC + response.read(_MAX_PLAYLIST)
        return response.geturl(), body.decode(errors="replace")


async def resolve_input(channel: Channel, settings: Settings) -> tuple[str, bool]:
    """Return (URL, is HLS playlist), using a single variant of a master playlist.

    Falls back to channel.url on any failure, so ffmpeg reports upstream errors.
    """
    timeout = settings.stall_timeout
    try:
        fetched = await asyncio.wait_for(
            asyncio.to_thread(_fetch_playlist, channel.url, channel.headers, timeout),
            timeout,
        )
    # Exception messages can contain the URL, which can hold credentials.
    except urllib.error.HTTPError as e:
        log.warning("%s: master playlist fetch failed: HTTP %d", channel.slug, e.code)
        return channel.url, False
    except Exception as e:
        log.warning(
            "%s: master playlist fetch failed: %s", channel.slug, type(e).__name__
        )
        return channel.url, False
    if fetched is None:
        return channel.url, False
    final_url, text = fetched
    if not (variants := parse_master(text, final_url)):
        return channel.url, True
    variant = choose_variant(variants, settings.max_bandwidth)
    if variant.separate_audio:
        log.info(
            "%s: variant %d has separate audio, using master playlist",
            channel.slug,
            variant.bandwidth,
        )
        return channel.url, True
    log.info(
        "%s: using variant BANDWIDTH=%d RESOLUTION=%s",
        channel.slug,
        variant.bandwidth,
        variant.resolution,
    )
    return variant.uri, True
