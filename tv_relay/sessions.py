import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class Session:
    slug: str
    last_poll: float


class SessionStore:
    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def create(self, slug: str) -> str:
        self._expire()
        token = secrets.token_urlsafe(32)
        self._sessions[token] = Session(slug, self._clock())
        return token

    def poll(self, token: str) -> str | None:
        """Extend the session and return its channel slug, or None if invalid."""
        self._expire()
        session = self._sessions.get(token)
        if session is None:
            return None
        session.last_poll = self._clock()
        return session.slug

    def _expire(self) -> None:
        cutoff = self._clock() - self._ttl
        for token in [t for t, s in self._sessions.items() if s.last_poll < cutoff]:
            del self._sessions[token]
