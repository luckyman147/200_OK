import os
from pathlib import Path


def pytest_configure(config):
    config.addinivalue_line("markers", "docker: needs a running Docker and the sandbox images (skipped otherwise)")
    # Dev-only: DB tests read admin secrets kept outside the repo (never inside the app folder).
    admin = Path.home() / ".council-admin" / "team-admin.env"
    if admin.is_file():
        os.environ.setdefault("COUNCIL_ADMIN_ENV", str(admin))
