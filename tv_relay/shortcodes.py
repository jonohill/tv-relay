import re
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

_CODE = re.compile(r"[0-9]{6}")
_FAILURE_WINDOW = 60


@dataclass(frozen=True)
class _Issued:
    slug: str
    at: float


class TooManyFailures(Exception):
    def __init__(self, retry_after: float):
        super().__init__("too many failed lookups")
        self.retry_after = retry_after


class ShortCodes:
    """Typable codes for channels. Each works for two rotations after its issue."""

    def __init__(
        self,
        rotation: float,
        max_failures: int,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._rotation = rotation
        self._max_failures = max_failures
        self._clock = clock
        self._codes: dict[str, _Issued] = {}
        self._failures: deque[float] = deque()

    def issue(self, slug: str) -> tuple[str, float]:
        """Return the channel's current code and the time until it rotates."""
        now = self._clock()
        self._expire(now)
        for code, issued in self._codes.items():
            remaining = issued.at + self._rotation - now
            if issued.slug == slug and remaining > 0:
                return code, remaining
        while (code := f"{secrets.randbelow(10**6):06d}") in self._codes:
            pass
        self._codes[code] = _Issued(slug, now)
        return code, self._rotation

    def lookup(self, code: str) -> str | None:
        """Return the code's channel slug, or None if invalid.

        Raises TooManyFailures, even for a valid code, while the limit on failed
        lookups is reached.
        """
        if not _CODE.fullmatch(code):
            return None
        now = self._clock()
        while self._failures and self._failures[0] + _FAILURE_WINDOW <= now:
            self._failures.popleft()
        if len(self._failures) >= self._max_failures:
            raise TooManyFailures(self._failures[0] + _FAILURE_WINDOW - now)
        self._expire(now)
        issued = self._codes.get(code)
        if issued is None:
            self._failures.append(now)
            return None
        return issued.slug

    def _expire(self, now: float) -> None:
        cutoff = now - 2 * self._rotation
        for code in [c for c, i in self._codes.items() if i.at <= cutoff]:
            del self._codes[code]
