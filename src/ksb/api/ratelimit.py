"""Sliding-window rate limiter, in memory: the api is a single process."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable

WINDOW_SECONDS = 60.0
MAX_KEYS = 10_000


class RateLimiter:
    """At most ``limit`` requests per key in any window of ``window`` seconds.

    Refused requests do not count. Keys are kept in the order of their last
    accepted request, so idle ones are dropped from the front at no cost. At most
    ``max_keys`` keys are tracked: while that many senders are active, a new one
    is refused, so a flood from many addresses cannot exhaust memory, and the
    known senders keep their own budget.
    """

    def __init__(
        self,
        limit: int,
        *,
        window: float = WINDOW_SECONDS,
        max_keys: int = MAX_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self.clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now = self.clock()
        start = now - self.window
        self._forget_idle(start)
        hits = self._hits.get(key)
        if hits is None:
            if len(self._hits) >= self.max_keys:
                return False
            hits = self._hits[key] = deque()
        while hits and hits[0] <= start:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        self._hits.move_to_end(key)
        return True

    def _forget_idle(self, start: float) -> None:
        while self._hits:
            oldest = next(iter(self._hits.values()))
            if oldest and oldest[-1] > start:
                return
            self._hits.popitem(last=False)
