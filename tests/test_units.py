import pytest

from tv_relay.ffmpeg import fatal_reason
from tv_relay.playlist import Timeline, parse_segments
from tv_relay.sessions import SessionStore
from tv_relay.shortcodes import ShortCodes, TooManyFailures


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


def test_short_code_rotates_and_previous_keeps_working():
    now = 0.0
    codes = ShortCodes(60, 5, clock=lambda: now)
    first, rotates_in = codes.issue("a")
    assert len(first) == 6 and first.isdecimal() and rotates_in == 60
    assert codes.issue("b")[0] != first
    now = 45
    assert codes.issue("a") == (first, 15)
    now = 60
    second, _ = codes.issue("a")
    assert second != first
    now = 119
    assert codes.lookup(first) == codes.lookup(second) == "a"
    now = 120
    assert codes.lookup(first) is None and codes.lookup(second) == "a"


def test_short_code_failure_limit():
    now = 0.0
    codes = ShortCodes(600, 2, clock=lambda: now)
    code, _ = codes.issue("a")
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    for malformed in ("", "12345", "1234567", "favicon", "\u0661" * 6):
        assert codes.lookup(malformed) is None
    assert codes.lookup(wrong) is None
    now = 10
    assert codes.lookup(wrong) is None
    now = 15
    for attempt in (code, wrong):
        with pytest.raises(TooManyFailures) as e:
            codes.lookup(attempt)
        assert e.value.retry_after == 45
    now = 60
    assert codes.lookup(code) == "a"


def test_short_code_retry_after_is_positive():
    now = 4.0 + 2**-50
    codes = ShortCodes(600, 1, clock=lambda: now)
    assert codes.lookup("000000") is None
    now = 64.0
    assert codes.lookup("000000") is None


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


def test_timeline_mixes_remote_and_local(tmp_path):
    timeline = Timeline(tmp_path, size=2, retained=5, target=2)
    timeline.begin_run()
    for name in ("a", "b", "c"):
        (tmp_path / name).touch()
    timeline.append("a", 2, "https://cdn.test/x/a")
    timeline.append("b", 2)
    assert "\nhttps://cdn.test/x/a\n" in timeline.render()
    assert "\nb\n" in timeline.render()
    assert timeline.path("a") is None and timeline.path("b") == tmp_path / "b"
    timeline.append("c", 2, "https://cdn.test/x/c")
    timeline.append("d", 2, "https://cdn.test/x/d")
    assert timeline.path("a") is None and timeline.path("b") == tmp_path / "b"
    timeline.clear()
    assert not (tmp_path / "b").exists()
    assert (tmp_path / "a").exists() and (tmp_path / "c").exists()


def test_timeline_evicts_local_segment_after_remote_ones(tmp_path):
    timeline = Timeline(tmp_path, size=1, retained=2, target=2)
    timeline.begin_run()
    (tmp_path / "a").touch()
    timeline.append("a", 2)
    for name in ("b", "c", "d"):
        timeline.append(name, 2, f"https://cdn.test/{name}")
    assert not (tmp_path / "a").exists() and timeline.path("a") is None
