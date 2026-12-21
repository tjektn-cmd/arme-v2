"""Lean cache abstraction: in-memory TTL/LRU by default, optional Redis with fallback."""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from typing import Any

from .logging_utils import get_logger

log = get_logger("arme_v2.cache")


class MemoryTTLCache:
    """Tiny thread-safe TTL + LRU cache. Zero extra infrastructure on t3.micro."""

    def __init__(self, max_items: int = 256, default_ttl_seconds: float = 60.0) -> None:
        self.max_items = max(1, int(max_items))
        self.default_ttl_seconds = float(default_ttl_seconds)
        self._data: OrderedDict[str, tuple[Any, float | None]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            value, expires_at = item
            if expires_at is not None and expires_at <= now:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: str, value: Any, ttl_seconds: float | None = None) -> None:
        ttl = self.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        expires_at = None if ttl <= 0 else time.monotonic() + ttl
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (value, expires_at)
            while len(self._data) > self.max_items:
                self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def stats(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            live = 0
            for key, (_value, expires_at) in list(self._data.items()):
                if expires_at is not None and expires_at <= now:
                    self._data.pop(key, None)
                else:
                    live += 1
            return {"backend": "memory", "items": live, "max_items": self.max_items}


class CacheService:
    """Use Redis when REDIS_URL is set and reachable; otherwise in-memory TTL/LRU."""

    def __init__(
        self,
        redis_url: str = "",
        max_items: int = 256,
        default_ttl_seconds: float = 60.0,
    ) -> None:
        self.redis_url = (redis_url or "").strip()
        self.memory = MemoryTTLCache(max_items=max_items, default_ttl_seconds=default_ttl_seconds)
        self._redis = None
        self.backend = "memory"
        if self.redis_url:
            self._try_redis()

    def _try_redis(self) -> None:
        try:
            import redis  # type: ignore
        except ImportError:
            log.warning("redis package not installed; using in-memory cache")
            self.backend = "memory"
            return
        try:
            client = redis.Redis.from_url(self.redis_url, socket_connect_timeout=0.4, socket_timeout=0.4)
            client.ping()
            self._redis = client
            self.backend = "redis"
        except Exception as exc:
            log.warning("Redis unavailable; falling back to in-memory cache", extra={"extra_fields": {"error": str(exc)}})
            self._redis = None
            self.backend = "memory"

    def _fallback(self) -> None:
        if self.backend != "memory":
            log.warning("Redis operation failed; falling back to in-memory cache")
        self._redis = None
        self.backend = "memory"

    def get(self, key: str) -> Any:
        if self._redis is not None:
            try:
                raw = self._redis.get(key)
                if raw is None:
                    return None
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                return json.loads(raw)
            except Exception:
                self._fallback()
        return self.memory.get(key)

    def set(self, key: str, value: Any, ttl_seconds: float | None = None) -> None:
        self.memory.set(key, value, ttl_seconds=ttl_seconds)
        if self._redis is not None:
            try:
                payload = json.dumps(value, default=str)
                ttl = self.memory.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
                if ttl and ttl > 0:
                    self._redis.setex(key, max(1, int(ttl)), payload)
                else:
                    self._redis.set(key, payload)
            except Exception:
                self._fallback()

    def delete(self, key: str) -> None:
        self.memory.delete(key)
        if self._redis is not None:
            try:
                self._redis.delete(key)
            except Exception:
                self._fallback()

    def stats(self) -> dict[str, Any]:
        stats = self.memory.stats()
        stats["backend"] = self.backend
        stats["redis_configured"] = bool(self.redis_url)
        return stats
