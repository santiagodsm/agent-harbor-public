"""Bound the audit rows (and log lines) that unauthenticated traffic can cause.

A stranger messaging the bot, or anything on the tailnet hitting the API with a bad token, must
not be able to grow agent.sqlite without limit. Per fixed window, each key (e.g. `telegram:<id>`,
`api:<ip>`) gets `per_key` writes and all keys together get `total`; the rest are counted and the
count is attached to that key's next admitted write as `suppressed`.
"""

from __future__ import annotations

import time
from collections.abc import Callable


class AuditSampler:
    def __init__(
        self,
        per_key: int = 5,
        total: int = 50,
        window_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.per_key, self.total, self.window_s, self.clock = per_key, total, window_s, clock
        self._window_start = clock()
        self._counts: dict[str, int] = {}
        self._admitted = 0
        self._suppressed: dict[str, int] = {}

    def admit(self, key: str) -> tuple[bool, int]:
        """(write this one?, how many were suppressed for this key since its last write)."""
        now = self.clock()
        if now - self._window_start >= self.window_s:
            self._window_start, self._counts, self._admitted = now, {}, 0
        n = self._counts.get(key, 0)
        if n >= self.per_key or self._admitted >= self.total:
            if key in self._suppressed or len(self._suppressed) < 10_000:
                self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False, 0
        self._counts[key] = n + 1
        self._admitted += 1
        return True, self._suppressed.pop(key, 0)
