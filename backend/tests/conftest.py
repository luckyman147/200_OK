import os
from pathlib import Path


def _use_throwaway_keyring():
    """Tests must never read, overwrite or delete the person's real saved sign-in in the system keyring."""
    try:
        import keyring
        from keyring.backend import KeyringBackend
        from keyring.errors import PasswordDeleteError
    except Exception:  # keyring not installed: nothing to protect
        return

    class ThrowawayKeyring(KeyringBackend):
        priority = 1

        def __init__(self):
            super().__init__()
            self._store = {}

        def get_password(self, service, username):
            return self._store.get((service, username))

        def set_password(self, service, username, password):
            self._store[(service, username)] = password

        def delete_password(self, service, username):
            if (service, username) not in self._store:
                raise PasswordDeleteError("not found")
            del self._store[(service, username)]

    keyring.set_keyring(ThrowawayKeyring())


def pytest_configure(config):
    # Tests must never read or write the real data folder (~/Council). Point the app at a throwaway one before
    # any test module imports it; modules that set their own COUNCIL_DATA still do, and the app is only imported once.
    import tempfile
    os.environ.setdefault("COUNCIL_DATA", tempfile.mkdtemp(prefix="council-suite-"))
    os.environ["COUNCIL_NO_ACCOUNT"] = "1"  # tests never read the real keyring session or switch accounts
    _use_throwaway_keyring()
    config.addinivalue_line("markers", "docker: needs a running Docker and the sandbox images (skipped otherwise)")
    # Dev-only: DB tests read admin secrets kept outside the repo (never inside the app folder).
    admin = Path.home() / ".council-admin" / "team-admin.env"
    if admin.is_file():
        os.environ.setdefault("COUNCIL_ADMIN_ENV", str(admin))


import pytest  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private data folder, so tests that sign in or switch accounts never touch other tests' data or the real one."""
    from app import db, remote
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "LEGACY_PATH", tmp_path / "council.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "council.db")
    monkeypatch.setattr(db, "ACTIVE_DIR", tmp_path)
    monkeypatch.setitem(remote._account, "id", None)
    db.init()
    return tmp_path
