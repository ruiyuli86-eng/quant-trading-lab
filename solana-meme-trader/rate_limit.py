"""Process-wide minimum-interval rate limiter and TTL cache."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Hashable


class RateLimiter:
    def __init__(self, min_interval_s: float):
        self.min_interval_s = float(min_interval_s)
        self._lock = threading.Lock()
        self._next = 0.0
        self.waits = 0

    def acquire(self) -> float:
        with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next - now)
            if wait:
                self.waits += 1
            self._next = max(now, self._next) + self.min_interval_s
        if wait:
            time.sleep(wait)
        return wait


class TTLCache:
    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict[Hashable, tuple[float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable) -> tuple[bool, Any]:
        with self._lock:
            row = self._data.get(key)
            if not row:
                self.misses += 1
                return False, None
            exp, val = row
            if exp < time.time():
                self._data.pop(key, None)
                self.misses += 1
                return False, None
            self.hits += 1
            return True, val

    def set(self, key: Hashable, value: Any, ttl_s: float) -> None:
        with self._lock:
            self._data[key] = (time.time() + float(ttl_s), value)

    def cached(self, key: Hashable, ttl_s: float, fn: Callable[[], Any]) -> tuple[Any, bool]:
        ok, val = self.get(key)
        if ok:
            return val, True
        val = fn()
        self.set(key, val, ttl_s)
        return val, False
