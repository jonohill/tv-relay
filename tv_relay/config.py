from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Durations are in seconds."""

    model_config = SettingsConfigDict(env_prefix="TV_RELAY_")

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
