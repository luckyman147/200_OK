"""The provider checks behind GET /providers.

A check can take many seconds (a CLI starting up, `auth status` timing out), and the screens poll while any is still
running. So: at most ONE check per provider runs at a time (polling never starts another copy of the same CLI), a check
that failed is reused for a short while instead of being re-run on every poll, and while a re-check runs the last known
answer is shown rather than blanking the provider."""
from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Callable, Optional

FAILED_REUSE_SECONDS = 15.0  # a failed answer is reused this long (successes are cheap: the provider caches hold them)


class _Slot:
    def __init__(self):
        self.future: Optional[Future] = None
        self.last: Optional[dict] = None      # the last finished answer, good or failed
        self.last_failed = False
        self.done_at = 0.0


class ProviderChecks:
    def __init__(self, info: Callable, placeholder: Callable, clock: Callable[[], float] = time.monotonic):
        self._info, self._placeholder, self._clock = info, placeholder, clock
        self._lock = threading.RLock()  # re-entrant: a check that finishes at once runs its callback inside collect()
        self._slots: dict[str, _Slot] = {}
        self._pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="provider-check")

    def _finish(self, provider, slot: _Slot, fut: Future) -> None:
        try:
            result, failed = fut.result(), False
            failed = bool((result.get("auth") or {}).get("error"))
        except Exception as e:  # noqa: BLE001
            result, failed = self._failed_item(provider, e), True
        with self._lock:
            if slot.future is fut:
                slot.last, slot.last_failed, slot.done_at = result, failed, self._clock()

    def _failed_item(self, provider, error: Exception) -> dict:
        item = {k: v for k, v in self._placeholder(provider).items() if k != "checking"}
        item["check"] = {"ok": False, "error": str(error) or error.__class__.__name__}
        return item

    def _start(self, provider, slot: _Slot) -> Future:
        fut = self._pool.submit(self._info, provider)
        slot.future = fut
        fut.add_done_callback(lambda f, p=provider, s=slot: self._finish(p, s, f))
        return fut

    def collect(self, providers: list, wait_seconds: float) -> list[dict]:
        """One entry per provider, in order. Waits up to `wait_seconds` for running checks, then answers with what it has."""
        futures = []
        with self._lock:
            for p in providers:
                slot = self._slots.setdefault(p.id, _Slot())
                running = slot.future is not None and not slot.future.done()
                reuse_failed = (slot.future is not None and slot.future.done() and slot.last_failed
                                and self._clock() - slot.done_at < FAILED_REUSE_SECONDS)
                futures.append(slot.future if running or reuse_failed else self._start(p, slot))
        wait(futures, timeout=wait_seconds)
        out = []
        for p, fut in zip(providers, futures):
            with self._lock:
                slot = self._slots[p.id]
                last = slot.last
            if fut.done():
                try:
                    item = fut.result()
                except Exception as e:  # noqa: BLE001
                    item = self._failed_item(p, e)
                out.append(item)
            elif last is not None:
                out.append(last)                      # still re-checking: keep showing the last known answer
            else:
                out.append(self._placeholder(p))      # never checked yet: the app shows a skeleton
        return out

    def forget(self, provider_id: str) -> None:
        """A test call or refresh of one provider: its remembered answer is no longer trusted."""
        with self._lock:
            slot = self._slots.get(provider_id)
            if slot:
                slot.last_failed = False
                if slot.future is not None and slot.future.done():
                    slot.future = None

    def forget_all(self) -> None:
        with self._lock:
            self._slots.clear()
