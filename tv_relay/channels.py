import tomllib
from collections import Counter
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic.dataclasses import dataclass

# URLs and headers can hold credentials, which must not reach logs.
_CONFIG = ConfigDict(extra="forbid", hide_input_in_errors=True)

_HeaderName = Annotated[str, Field(pattern=r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")]
_HeaderValue = Annotated[str, Field(pattern=r"^[^\r\n\x00]*$")]


@dataclass(frozen=True, config=_CONFIG)
class Channel:
    # Used as a directory name, so it must not allow separators or dots.
    slug: Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)]
    name: Annotated[str, Field(min_length=1)]
    logo: str
    url: Annotated[str, Field(pattern=r"^https?://[^\s\x00]+$")]
    headers: dict[_HeaderName, _HeaderValue] = Field(default_factory=dict)


class _ChannelFile(BaseModel):
    model_config = _CONFIG

    channels: Annotated[list[Channel], Field(min_length=1)]

    @field_validator("channels")
    @classmethod
    def _unique_slugs(cls, channels: list[Channel]) -> list[Channel]:
        counts = Counter(c.slug for c in channels)
        if duplicates := [slug for slug, count in counts.items() if count > 1]:
            raise ValueError(f"duplicate slugs: {', '.join(duplicates)}")
        return channels


class ChannelFileError(Exception):
    pass


def load_channels(path: Path) -> list[Channel]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return _ChannelFile.model_validate(data).channels
    except OSError as e:
        raise ChannelFileError(f"cannot read {path}: {e.strerror}") from e
    except (ValidationError, ValueError) as e:
        raise ChannelFileError(f"invalid channels file {path}: {e}") from e
