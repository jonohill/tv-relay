import pytest

from tv_relay.ffmpeg import fatal_reason
from tv_relay.playlist import Timeline, parse_segments
from tv_relay.sessions import SessionStore


def test_session_expiry_slides():
    now = 0.0
    store = SessionStore(10, clock=lambda: now)
    token = store.create("a")
    now = 9
    assert store.poll(token) == "a"
    now = 18
    assert store.poll(token) == "a"
    now = 29
    assert store.poll(token) is None


def test_parse_ignores_incomplete_entry():
    assert parse_segments("#EXTM3U\n#EXTINF:2.0,\n/x/a.ts\n#EXTINF:2.0,\n") == [
        ("a.ts", 2.0)
    ]
    assert parse_segments("") == []


def test_timeline_sequences_across_runs(tmp_path):
    timeline = Timeline(tmp_path, size=2, retained=1, target=2)
    timeline.begin_run()
    for name in ("a", "b"):
        (tmp_path / name).touch()
        timeline.append(name, 2)
    assert "#EXT-X-DISCONTINUITY\n" not in timeline.render()
    timeline.begin_run()
    timeline.append("c", 3.6)
    assert "#EXT-X-DISCONTINUITY\n#EXTINF:3.600000,\nc" in timeline.render()
    assert "TARGETDURATION:4" in timeline.render()
    timeline.append("d", 2)
    assert not (tmp_path / "a").exists() and (tmp_path / "b").exists()
    assert "DISCONTINUITY-SEQUENCE:0" in timeline.render()
    timeline.append("e", 2)
    assert "MEDIA-SEQUENCE:3" in timeline.render()
    assert "DISCONTINUITY-SEQUENCE:1" in timeline.render()
    timeline.clear()
    assert not timeline.ready and "MEDIA-SEQUENCE:5" in timeline.render()


@pytest.mark.parametrize(
    "lines,expected",
    [
        (["HTTP error 404 Not Found", "Error opening input: x"], "HTTP 404"),
        (["HTTP error 404 Not Found"], None),
        (["HTTP error 503 Busy", "Error opening input: x"], None),
        (["Unrecognized option 'x'."], "configuration"),
    ],
)
def test_fatal_reason(lines, expected):
    reason = fatal_reason(lines)
    assert reason is None if expected is None else expected in reason
