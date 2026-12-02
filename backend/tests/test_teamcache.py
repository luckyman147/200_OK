"""The in-memory team cache: freshness states, keys, per-account invalidation, generations, LRU. A fake clock, no waiting."""
import threading

from app import teamcache
from app.teamcache import Entry, TeamCache


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make():
    clock = Clock()
    return TeamCache(clock), clock


def entry(clock, body=b"[]", etag='W/"a"'):
    return Entry(body=body, status=200, content_type="application/json", etag=etag, fetched_at=clock.t)


def put(cache, clock, account="a", path="/team/x", query=None, **kw):
    key = cache.key(account, path, query or {})
    assert cache.store(key, entry(clock, **kw), cache.generation(account))
    return key


def test_an_entry_is_hit_then_stale_then_expired_with_its_tag_kept():
    cache, clock = make()
    key = put(cache, clock, etag='W/"v1"')
    for age, state in ((0, "hit"), (14.9, "hit"), (15, "stale"), (599, "stale"), (600, "expired")):
        clock.t = 1000.0 + age
        got, e = cache.lookup(key)
        assert got == state and e is not None and e.etag == 'W/"v1"', (age, got)   # expired still hands back the tag to revalidate with
    assert cache.lookup(cache.key("a", "/team/none", {})) == ("miss", None)


def test_keys_differ_by_account_path_query_and_cache_version_but_not_query_order():
    cache, _ = make()
    base = cache.key("a", "/team/x", {"p": "1", "q": "2"})
    assert base == cache.key("a", "/team/x", {"q": "2", "p": "1"})
    assert len({base, cache.key("b", "/team/x", {"p": "1", "q": "2"}), cache.key("a", "/team/y", {"p": "1", "q": "2"}),
                cache.key("a", "/team/x", {"p": "1"})}) == 4
    old = base
    teamcache.CACHE_VERSION += 1
    try:
        assert cache.key("a", "/team/x", {"p": "1", "q": "2"}) != old        # a new app shape never reads older entries
    finally:
        teamcache.CACHE_VERSION -= 1


def test_invalidate_drops_only_that_accounts_entries_and_bumps_only_its_generation():
    cache, clock = make()
    ka, kb = put(cache, clock, "a"), put(cache, clock, "b")
    ga, gb = cache.generation("a"), cache.generation("b")
    cache.invalidate("a")
    assert cache.lookup(ka) == ("miss", None) and cache.lookup(kb)[0] == "hit"
    assert cache.generation("a") == ga + 1 and cache.generation("b") == gb


def test_a_store_that_started_before_an_invalidation_is_refused():
    cache, clock = make()
    key = cache.key("a", "/team/x", {})
    started_in = cache.generation("a")           # a background refresh remembers this when it starts
    cache.invalidate("a")                        # then a write happens
    assert cache.store(key, entry(clock), started_in) is False
    assert cache.lookup(key) == ("miss", None)   # the old data did not come back


def test_touch_resets_the_age_but_only_in_the_same_generation():
    cache, clock = make()
    key = put(cache, clock)
    clock.t += 20
    assert cache.lookup(key)[0] == "stale"
    old_generation = cache.generation("a")
    cache.invalidate("a")
    key = put(cache, clock)                      # entry again, in the new generation
    clock.t += 20
    cache.touch(key, old_generation)             # an old refresh's "not modified" is ignored
    assert cache.lookup(key)[0] == "stale"
    cache.touch(key, cache.generation("a"))
    assert cache.lookup(key)[0] == "hit"


def test_the_least_recently_used_entry_is_evicted_and_a_lookup_protects_an_entry(monkeypatch):
    monkeypatch.setattr(teamcache, "MAX_ENTRIES", 3)
    cache, clock = make()
    k1, k2, k3 = (put(cache, clock, path=f"/team/{i}") for i in (1, 2, 3))
    cache.lookup(k1)                             # k1 was just used, so k2 is now the oldest
    k4 = put(cache, clock, path="/team/4")
    assert cache.size() == 3
    assert cache.lookup(k2) == ("miss", None)
    assert all(cache.lookup(k)[0] == "hit" for k in (k1, k3, k4))


def test_only_one_refresh_per_key_at_a_time():
    cache, _ = make()
    key = cache.key("a", "/team/x", {})
    assert cache.begin_refresh(key) is True
    assert cache.begin_refresh(key) is False
    cache.end_refresh(key)
    assert cache.begin_refresh(key) is True


def test_clear_empties_everything_and_cancels_refreshes_in_flight():
    cache, clock = make()
    key = put(cache, clock)
    started_in = cache.generation("a")
    cache.clear()
    assert cache.size() == 0 and cache.lookup(key) == ("miss", None)
    assert cache.store(key, entry(clock), started_in) is False       # a refresh from before sign-out cannot refill it


def test_many_threads_storing_leave_a_consistent_cache(monkeypatch):
    monkeypatch.setattr(teamcache, "MAX_ENTRIES", 20)
    cache, clock = make()
    errors = []

    def work(n):
        try:
            for i in range(60):
                put(cache, clock, account=f"acct{n % 3}", path=f"/team/{n}-{i}")
                cache.lookup(cache.key(f"acct{n % 3}", f"/team/{n}-{i - 1}", {}))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and cache.size() <= 20


def test_drop_removes_one_entry_but_only_in_the_same_generation():
    cache, clock = make()
    keep = put(cache, clock, path="/team/keep")
    gone = put(cache, clock, path="/team/gone")
    cache.drop(gone, cache.generation("a"))
    assert cache.lookup(gone) == ("miss", None) and cache.lookup(keep)[0] == "hit"
    again = put(cache, clock, path="/team/gone")
    stale_generation = cache.generation("a")
    cache.invalidate("a")                                   # a write happened after that reader began
    fresh = put(cache, clock, path="/team/gone")
    cache.drop(fresh, stale_generation)                     # an old reader must not remove newer data
    assert cache.lookup(fresh)[0] == "hit"
