import pytest

from tv_relay.upstream import choose_variant, parse_attributes, parse_master

BASE = "https://cdn.example/live/abc/master.m3u8?token=1"

MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.64001f,mp4a.40.2"
800/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"
https://other.example/2500.m3u8?t=x

#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=416x234
/abs/400.m3u8
"""


def test_attributes_with_quoted_commas():
    assert parse_attributes('BANDWIDTH=1,CODECS="avc1.64001f,mp4a.40.2",X=y') == {
        "BANDWIDTH": "1",
        "CODECS": "avc1.64001f,mp4a.40.2",
        "X": "y",
    }


def test_uris_resolved_against_base():
    variants = parse_master(MASTER, BASE)
    assert [(v.bandwidth, v.uri, v.resolution) for v in variants] == [
        (800000, "https://cdn.example/live/abc/800/index.m3u8", "640x360"),
        (2500000, "https://other.example/2500.m3u8?t=x", "1280x720"),
        (400000, "https://cdn.example/abs/400.m3u8", "416x234"),
    ]


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(None, 2500000), (2000000, 800000), (800000, 800000), (100, 400000)],
)
def test_choose_variant(limit, expected):
    assert choose_variant(parse_master(MASTER, BASE), limit).bandwidth == expected


def test_media_playlist_has_no_variants():
    media = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg0.ts\n"
    assert parse_master(media, BASE) == []


def test_separate_audio_rendition():
    master = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO="aac"
video.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=500,AUDIO="muxed"
muxed.m3u8
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",URI="audio.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="muxed",NAME="English"
"""
    video, muxed = parse_master(master, BASE)
    assert video.separate_audio and not muxed.separate_audio
