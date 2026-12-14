"""
Sliding-window rate limiter.

In-process, which is right for a single instance. Running several instances
means swapping the store for Redis (same interface: hit(key) -> retry_after).
"""

import time
from collections import deque
from typing import Deque, Dict, Optional

from fastapi import HTTPException


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0, max_keys: int = 50_000):
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._hits: Dict[str, Deque[float]] = {}

    def hit(self, key: str) -> Optional[float]:
        """Record a hit. Returns None if allowed, else seconds until the next slot."""
        now = time.monotonic()
        q = self._hits.get(key)
        if q is None:
            if len(self._hits) >= self.max_keys:
                self._evict(now)
            q = self._hits[key] = deque()
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return self.window - (now - q[0])
        q.append(now)
        return None

    def check(self, key: str, what: str = "requests") -> None:
        wait = self.hit(key)
        if wait is not None:
            raise HTTPException(
                429, f"Too many {what}. Try again in {int(wait) + 1} seconds.",
                headers={"Retry-After": str(int(wait) + 1)})

    def _evict(self, now: float) -> None:
        for k in [k for k, q in self._hits.items() if not q or now - q[-1] >= self.window]:
            del self._hits[k]
