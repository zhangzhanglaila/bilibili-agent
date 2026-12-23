"""TTL cache with LRU eviction and hit/miss statistics for LLM responses.

Cached keys:
  - video analyze : by BV ID (or URL hash)
  - creator brief  : by topic hash
  - chat frequent  : by message hash (short TTL)
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple


class TTLCache:
    """Thread-safe TTL cache.

    * 过期条目在读取时惰性清理，并在写入/统计时顺带清理，避免长期占用内存；
    * 容量满时按 LRU（最近最少使用）淘汰，而不是按过期时间近似；
    * 记录 hits / misses，用于在 /api/cache-stats 与看板上展示真实命中率。
    """

    def __init__(self, max_size: int = 256, default_ttl: float = 300.0):
        self._store: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self._max_size = max(1, int(max_size))
        self._default_ttl = float(default_ttl)
        self._hits = 0
        self._misses = 0
        self._sets = 0
        self._evictions = 0

    def _purge_expired_locked(self, now: float) -> None:
        expired_keys = [key for key, (expires_at, _) in self._store.items() if now > expires_at]
        for key in expired_keys:
            del self._store[key]

    def get(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None
            expires_at, value = entry
            if now > expires_at:
                del self._store[key]
                self._misses += 1
                return None
            self._store.move_to_end(key)
            self._hits += 1
            return value

    def set(self, key: str, value: Any, ttl: Optional[float] = None) -> None:
        ttl = self._default_ttl if ttl is None else float(ttl)
        expires_at = time.time() + ttl
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            elif len(self._store) >= self._max_size:
                self._purge_expired_locked(time.time())
                while len(self._store) >= self._max_size:
                    self._store.popitem(last=False)
                    self._evictions += 1
            self._store[key] = (expires_at, value)
            self._sets += 1

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._store.pop(key, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def stats(self) -> dict:
        now = time.time()
        with self._lock:
            active = sum(1 for _, (exp, _) in self._store.items() if now <= exp)
            expired = len(self._store) - active
            total_lookups = self._hits + self._misses
            return {
                "total_entries": len(self._store),
                "active": active,
                "expired": expired,
                "max_size": self._max_size,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(self._hits / total_lookups, 4) if total_lookups else 0.0,
                "sets": self._sets,
                "evictions": self._evictions,
            }


# Global cache instances with different TTLs
video_cache = TTLCache(max_size=128, default_ttl=600.0)  # 10 min for video analysis
creator_cache = TTLCache(max_size=128, default_ttl=300.0)  # 5 min for creative
chat_cache = TTLCache(max_size=256, default_ttl=60.0)   # 1 min for chat

_BV_RE = re.compile(r"BV[a-zA-Z0-9]{10}")


def _hash(*parts: str) -> str:
    raw = "|".join(part.strip().lower() for part in parts if part.strip())
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def video_cache_key(url: str) -> str:
    # Extract BV ID or use URL hash
    bv_match = _BV_RE.search(url or "")
    if bv_match:
        return f"video:{bv_match.group(0)}"
    return f"video:{_hash(url)}"


def creator_cache_key(field: str, direction: str, idea: str, partition: str) -> str:
    return f"creator:{_hash(field, direction, idea, partition)}"


def chat_cache_key(message: str, creator_context: dict) -> str:
    ctx_hash = _hash(
        creator_context.get("direction", ""),
        creator_context.get("partition", ""),
    )
    return f"chat:{_hash(message)}:{ctx_hash}"
