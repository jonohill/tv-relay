from pathlib import Path

import pytest

from tv_relay.app import create_app
from tv_relay.channels import ChannelFileError, load_channels
from tv_relay.config import Settings

ENTRY = '[[channels]]\nslug = "a"\nname = "A"\nlogo = "l"\nurl = "https://x/secret"\n'


def test_example_file_is_valid():
    path = Path(__file__).parent.parent / "channels.example.toml"
    assert [c.slug for c in load_channels(path)] == ["mux-test", "apple-test"]


def test_headers(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(ENTRY + 'headers = { Referer = "https://y/" }\n')
    assert load_channels(path)[0].headers == {"Referer": "https://y/"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "channels = []",
        "not toml",
        ENTRY + ENTRY,
        ENTRY.replace('"a"', '"../a"'),
        ENTRY.replace('"a"', '"A"'),
        ENTRY.replace('"a"', '"a\\n"'),
        ENTRY.replace("https:", "file:"),
        ENTRY.replace('name = "A"\n', ""),
        ENTRY + 'typo = "x"\n',
        ENTRY + 'headers = { X = "a\\r\\nY: b" }\n',
    ],
)
def test_invalid_file(tmp_path, text):
    path = tmp_path / "c.toml"
    path.write_text(text)
    with pytest.raises(ChannelFileError, match="c.toml") as error:
        load_channels(path)
    assert "secret" not in str(error.value)


def test_invalid_utf8(tmp_path):
    path = tmp_path / "c.toml"
    path.write_bytes(b"\xff")
    with pytest.raises(ChannelFileError):
        load_channels(path)


def test_configured_path_is_loaded(tmp_path, monkeypatch):
    path = tmp_path / "c.toml"
    monkeypatch.setenv("TV_RELAY_CHANNELS_FILE", str(path))
    with pytest.raises(ChannelFileError, match="cannot read"):
        create_app()
    path.write_text(ENTRY)
    assert Settings().channels_file == path
    create_app()
