"""Sliding-window rate limiter (in-process). Behind several workers each worker limits separately;
put a reverse-proxy/Redis limiter in front if you scale out (documented in CHATBOT_ARCHITECTURE.md)."""
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, max_events: int, window_seconds: float) -> None:
        self.max, self.window = max_events, window_seconds
        self._hits: dict[str, deque] = defaultdict(deque)

    def hit(self, key: str) -> bool:
        """Record an event; True if it is within the limit, False if the caller is over it."""
        q, now = self._hits[key], time.monotonic()
        while q and now - q[0] > self.window:
            q.popleft()
        q.append(now)
        return len(q) <= self.max

    def over(self, key: str) -> bool:  # check without recording
        q, now = self._hits[key], time.monotonic()
        while q and now - q[0] > self.window:
            q.popleft()
        return len(q) >= self.max

    def reset(self) -> None:
        self._hits.clear()
