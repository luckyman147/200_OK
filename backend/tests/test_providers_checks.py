"""The provider checks behind GET /providers: one check per provider at a time (polling must not pile up CLI
processes), a failed slow check settles instead of staying "checking" for ever, and a re-check never blanks a
provider that was already known."""
import os
import tempfile
import threading
import time

os.environ["COUNCIL_DATA"] = tempfile.mkdtemp(prefix="council-prov-checks-")   # before the app is imported
os.environ["COUNCIL_TOKEN"] = "t0k"
os.environ["COUNCIL_NO_WARMUP"] = "1"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main, providers  # noqa: E402

AUTH = {"Authorization": "Bearer t0k"}


class Probe:
    """A provider that counts how often it is checked and can be slow, failing or crashing."""
    kind = "cli"

    def __init__(self, pid, delay=0.0, error=None, crash=False):
        self.id, self.label = pid, pid.title()
        self.delay, self.error, self.crash = delay, error, crash
        self.checks = 0
        self.lock = threading.Lock()

    def detect(self):
        with self.lock:
            self.checks += 1
        time.sleep(self.delay)
        if self.crash:
            raise RuntimeError("the CLI exploded")
        return {"installed": True, "version": "1.0", "compatible": True, "missing_flags": [], "path": "/bin/x"}

    def auth_status(self):
        return {"logged_in": self.error is None, **({"error": self.error} if self.error else {})}

    def usage(self):
        return {"confidence": "exact", "unit": "pct", "used": 10, "limit": 100, "resets_at": None, "label": "10%", "read_at": None}

    def extra(self):
        return {}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "PROVIDERS_WAIT", 0.2)
    main._provider_checks.forget_all()
    yield TestClient(main.app)
    main._provider_checks.forget_all()


def use(monkeypatch, *probes):
    monkeypatch.setattr(providers, "PROVIDERS", {p.id: p for p in probes})
    monkeypatch.setattr(providers, "_verified", {})


def listing(client):
    return {i["id"]: i for i in client.get("/providers", headers=AUTH).json()}


def test_polling_while_a_check_runs_does_not_start_another_copy(client, monkeypatch):
    slow = Probe("slow", delay=1.5)
    use(monkeypatch, slow)
    for _ in range(3):                                                  # the app polls every 2 s while a provider is checking
        assert listing(client)["slow"]["checking"] is True
    time.sleep(1.2)                                                     # let the one check finish before the test ends
    assert slow.checks == 1


def test_a_slow_check_that_fails_settles_instead_of_staying_a_placeholder(client, monkeypatch):
    slow_fail = Probe("claude", delay=0.6, error="auth status timed out")
    use(monkeypatch, slow_fail)
    assert listing(client)["claude"]["checking"] is True                # not finished within the wait
    time.sleep(0.9)
    again = listing(client)["claude"]
    assert "checking" not in again and again["installed"] is True       # the person sees it, as "not logged in"
    assert again["auth"]["logged_in"] is False and again["auth"]["error"] == "auth status timed out"
    assert listing(client)["claude"]["auth"]["error"] and slow_fail.checks == 1   # and the failed answer is reused, not re-run on every poll


def test_a_check_that_crashes_settles_with_an_error_instead_of_failing_the_whole_list(client, monkeypatch):
    use(monkeypatch, Probe("good"), Probe("bad", crash=True))
    items = listing(client)
    assert "checking" not in items["bad"] and items["bad"]["installed"] is False
    assert "exploded" in items["bad"]["check"]["error"]
    assert items["good"]["installed"] is True                          # one broken CLI does not take the others down


def test_a_re_check_keeps_showing_what_was_already_known(client, monkeypatch):
    p = Probe("opencode")
    use(monkeypatch, p)
    assert listing(client)["opencode"]["version"] == "1.0"
    p.delay = 1.0                                                       # the next check is slow
    during = listing(client)["opencode"]
    assert "checking" not in during and during["version"] == "1.0"      # the provider does not vanish into a skeleton
    time.sleep(1.1)


def test_a_refresh_of_one_provider_forgets_only_its_own_failed_answer(client, monkeypatch):
    bad, other = Probe("claude", error="x"), Probe("other", error="y")
    use(monkeypatch, bad, other)
    listing(client)
    assert (bad.checks, other.checks) == (1, 1)
    main._provider_checks.forget("claude")
    listing(client)
    assert (bad.checks, other.checks) == (2, 1)
