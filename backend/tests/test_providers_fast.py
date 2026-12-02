"""GET /providers must answer quickly even when a CLI check is slow: finished providers are real, unfinished ones come
back as "checking" placeholders while their check carries on, and the next call returns the real data."""
import os
import tempfile
import time

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="council-prov-test-")   # before the app is imported
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main, providers  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


class Stub:
    """A provider whose check takes `delay` seconds the first time and is remembered afterwards (as the real ones are)."""
    kind = "cli"

    def __init__(self, pid, delay=0.0):
        self.id, self.label, self.delay, self._memo = pid, pid.title(), delay, None

    def detect(self):
        if self._memo is None:
            time.sleep(self.delay)
            self._memo = {"installed": True, "version": "1.0", "compatible": True, "missing_flags": [], "path": "/bin/x"}
        return self._memo

    def auth_status(self):
        return {"logged_in": True}

    def usage(self):
        return {"confidence": "exact", "unit": "pct", "used": 10, "limit": 100, "resets_at": None, "label": "10%", "read_at": None}

    def extra(self):
        return {}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "PROVIDERS_WAIT", 0.2)
    return TestClient(main.app)


def use(monkeypatch, *stubs):
    monkeypatch.setattr(providers, "PROVIDERS", {s.id: s for s in stubs})
    monkeypatch.setattr(providers, "_verified", {})


def test_a_slow_provider_comes_back_as_a_placeholder_within_the_wait(client, monkeypatch):
    use(monkeypatch, Stub("fast"), Stub("slow", delay=1.5))
    started = time.perf_counter()
    r = client.get("/providers", headers=AUTH)
    assert time.perf_counter() - started < 1.0                         # it did not wait for the 1.5 s check
    items = {i["id"]: i for i in r.json()}
    assert list(items) == ["fast", "slow"]                              # the order is kept
    assert "checking" not in items["fast"] and items["fast"]["installed"] is True
    slow = items["slow"]
    assert slow["checking"] is True and slow["label"] == "Slow" and slow["kind"] == "cli"
    assert slow["auth"] == {"logged_in": False} and slow["usage"]["confidence"] == "unavailable"   # every field a screen reads is present


def test_the_slow_check_still_finishes_and_the_next_call_has_real_data(client, monkeypatch):
    use(monkeypatch, Stub("slow", delay=0.6))
    assert client.get("/providers", headers=AUTH).json()[0]["checking"] is True
    time.sleep(0.9)                                                     # the check carried on in the background
    again = client.get("/providers", headers=AUTH).json()[0]
    assert "checking" not in again and again["installed"] is True and again["version"] == "1.0"


def test_fast_providers_return_real_data_without_placeholders(client, monkeypatch):
    use(monkeypatch, Stub("a"), Stub("b"))
    items = client.get("/providers", headers=AUTH).json()
    assert [i["id"] for i in items] == ["a", "b"] and not any("checking" in i for i in items)
    assert all(i["usage"]["confidence"] == "exact" for i in items)


def test_waiting_for_a_slow_check_does_not_block_other_requests(client, monkeypatch):
    use(monkeypatch, Stub("slow", delay=1.2))
    client.get("/providers", headers=AUTH)
    started = time.perf_counter()
    assert client.get("/health").status_code == 200                      # still answering while the check runs
    assert time.perf_counter() - started < 0.5
