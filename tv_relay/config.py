from pathlib import Path
from typing import Self

from pydantic import HttpUrl, PositiveFloat, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_S3_REQUIRED = (
    "s3_endpoint",
    "s3_access_key_id",
    "s3_secret_access_key",
    "s3_bucket",
    "s3_public_url",
)


class Settings(BaseSettings):
    """Durations are in seconds."""

    model_config = SettingsConfigDict(env_prefix="TV_RELAY_", env_ignore_empty=True)

    base_url: str = "http://localhost:8000"
    """Public URL of this server, used to build stream URLs."""
    channels_file: Path = Path("channels.toml")
    """TOML file listing the channels."""
    segment_dir: Path = Path("segments")
    """Parent of the per-channel segment dirs."""
    ffmpeg_path: str = "ffmpeg"
    """ffmpeg executable name or path."""

    session_ttl: float = 30 * 60
    """Time after its last poll that a session expires."""
    short_code_rotation: PositiveFloat = 60
    """Time until a channel's short code is replaced. The previous code keeps
    working for one more rotation.

    A proxy that adds authentication must let `/s/` and `/stream/` through.
    """
    short_code_max_failures: PositiveInt = 20
    """Failed short code lookups per minute, across all clients, before every
    lookup is refused."""
    channel_idle_timeout: float = 5 * 60
    """Time after a channel's last poll that its ffmpeg stops."""
    playlist_wait: float = 10
    """Maximum time a playlist request waits for a first segment."""

    segment_time: float = 2
    """Target segment duration. Segments are cut at upstream keyframes."""
    playlist_size: int = 15
    """Number of segments in the client playlist."""
    retained_segments: int = 10
    """Number of segments kept on disk after leaving the playlist."""
    probe_size: int = 5_000_000
    """Maximum bytes of input ffmpeg probes. Too low can lose audio."""
    analyze_duration: float = 5
    """Maximum input duration ffmpeg probes. Too low can lose audio."""
    read_rate: float = 1.05
    """Input read speed, as a multiple of real time."""
    initial_burst: float = 8
    """Input duration read unpaced at startup."""
    max_bandwidth: int | None = None
    """Highest HLS variant BANDWIDTH to use, in bits/s. None means no limit."""
    audio_bitrate: PositiveInt | None = None
    """Bitrate of the audio-only stream, in bits/s, re-encoded as stereo AAC.

    None copies the upstream audio, which uses less CPU. Set it to save more
    bandwidth, or if players can't decode the upstream audio.
    """
    upstream_proxy: bool = True
    """Fetch HLS playlists and segments for ffmpeg over kept-alive connections."""
    prefetch_segments: int = 2
    """Number of segments the upstream proxy fetches ahead of ffmpeg."""

    stall_timeout: float = 15
    """Time without a new segment before a restart. Also the network I/O timeout."""
    max_failures: int = 5
    """Consecutive runs without a segment before a channel fails."""
    backoff_initial: float = 0.5
    """Initial restart delay. Doubles with each consecutive failure."""
    backoff_max: float = 30
    """Maximum delay between restarts."""
    poll_interval: float = 0.2
    """Interval between checks for new segments."""

    s3_endpoint: HttpUrl | None = None
    """Endpoint of S3-compatible storage for segments, such as
    `https://<account>.r2.cloudflarestorage.com` for Cloudflare R2.

    Segments are uploaded there when all of `s3_endpoint`, `s3_access_key_id`,
    `s3_secret_access_key`, `s3_bucket` and `s3_public_url` are set, and served
    from the relay when none are. Uploads use path-style URLs and
    `UNSIGNED-PAYLOAD`, so the storage must accept both. The relay always serves
    audio-only segments itself.
    """
    s3_region: str = "auto"
    """Signing region. `auto` suits Cloudflare R2. AWS needs the bucket's region."""
    s3_access_key_id: str | None = None
    """Access key ID of credentials that can write objects to the bucket."""
    s3_secret_access_key: SecretStr | None = None
    """Secret access key of the credentials."""
    s3_bucket: str | None = None
    """Bucket for segments. Needs a lifecycle rule that deletes old objects."""
    s3_public_url: HttpUrl | None = None
    """Public base URL of the bucket, such as its custom domain.

    Players fetch segments from it cross-origin, so the bucket needs a CORS rule
    allowing GET.
    """
    s3_upload_timeout: float = 1.5
    """Maximum upload time. A slower segment is served from the relay instead."""
    s3_retry_interval: float = 60
    """Time after a failed upload during which segments are served from the relay."""

    @property
    def s3_enabled(self) -> bool:
        return self.s3_endpoint is not None

    @model_validator(mode="after")
    def _check_s3(self) -> Self:
        missing = [name for name in _S3_REQUIRED if getattr(self, name) is None]
        if missing and len(missing) < len(_S3_REQUIRED):
            names = ", ".join(f"TV_RELAY_{name.upper()}" for name in missing)
            raise ValueError(f"S3 storage is partly configured. Also set {names}.")
        return self
