"""The in-memory cache for team data, kept by the local backend on this computer. Memory only: it is empty after the app
closes and nothing is written to disk. It is per account (one account never reads another's entries) and versioned
(the key carries CACHE_VERSION and each entry the server's ETag), so a changed app shape or changed data is never
served as if it were current."""
from __future__ import annotations

import dataclasses
import threading
import time
from collections import OrderedDict
from typing import Callable, Optional

CACHE_VERSION = 1            # bump when the shape of cached replies changes: older entries become unreachable
FRESH_SECONDS = 15.0         # younger than this: served without asking the server
MAX_STALE_SECONDS = 600.0    # up to this: served at once while a background refresh runs; older: fetched first
MAX_ENTRIES = 200            # least recently used entries are dropped beyond this


@dataclasses.dataclass
class Entry:
    body: bytes
    status: int
    content_type: str
    etag: Optional[str]
    fetched_at: float


class TeamCache:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: "OrderedDict[tuple, Entry]" = OrderedDict()
        self._gen: dict[str, int] = {}      # per account: bumped by every invalidation
        self._epoch = 0                     # bumped by clear(): changes every account's generation
        self._refreshing: set[tuple] = set()

    @staticmethod
    def key(account: Optional[str], path: str, query: dict) -> tuple:
        return (account or "", CACHE_VERSION, path, tuple(sorted((str(k), str(v)) for k, v in (query or {}).items())))

    def _generation(self, account: str) -> int:
        return self._gen.get(account, 0) + self._epoch

    def generation(self, account: Optional[str]) -> int:
        """A refresh remembers this when it starts and passes it back to store(); a write in between makes it differ."""
        with self._lock:
            return self._generation(account or "")

    def lookup(self, key: tuple) -> tuple[str, Optional[Entry]]:
        """("hit" | "stale" | "expired" | "miss", entry). An expired entry is returned so its tag can be re-asked."""
        with self._lock:
            e = self._entries.get(key)
            if e is None:
                return "miss", None
            self._entries.move_to_end(key)
            age = self._clock() - e.fetched_at
            return ("hit" if age < FRESH_SECONDS else "stale" if age < MAX_STALE_SECONDS else "expired"), e

    def store(self, key: tuple, entry: Entry, generation: int) -> bool:
        """Keep a reply, unless the account was invalidated since `generation` was read (then it may be old data)."""
        with self._lock:
            if generation != self._generation(key[0]):
                return False
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > MAX_ENTRIES:
                self._entries.popitem(last=False)
            return True

    def touch(self, key: tuple, generation: int) -> None:
        """The server said "not modified": the entry is current again."""
        with self._lock:
            e = self._entries.get(key)
            if e is not None and generation == self._generation(key[0]):
                self._entries[key] = dataclasses.replace(e, fetched_at=self._clock())

    def drop(self, key: tuple, generation: int) -> None:
        """The server refused this read (access removed, item deleted): forget the old copy, unless a newer write already did."""
        with self._lock:
            if generation == self._generation(key[0]):
                self._entries.pop(key, None)

    def invalidate(self, account: Optional[str]) -> None:
        """A write happened (or the account changed): forget that account's entries and cancel its refreshes in flight."""
        acct = account or ""
        with self._lock:
            self._gen[acct] = self._gen.get(acct, 0) + 1
            for k in [k for k in self._entries if k[0] == acct]:
                del self._entries[k]

    def clear(self) -> None:
        """Sign-out: forget everything for every account."""
        with self._lock:
            self._entries.clear()
            self._epoch += 1

    def begin_refresh(self, key: tuple) -> bool:
        with self._lock:
            if key in self._refreshing:
                return False
            self._refreshing.add(key)
            return True

    def end_refresh(self, key: tuple) -> None:
        with self._lock:
            self._refreshing.discard(key)

    def now(self) -> float:
        return self._clock()

    def size(self) -> int:
        with self._lock:
            return len(self._entries)
