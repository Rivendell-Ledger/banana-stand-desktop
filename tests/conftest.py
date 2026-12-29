"""Test isolation: point the app at a throwaway database before it is imported."""
import os
import tempfile
from pathlib import Path

_BASE = Path(tempfile.mkdtemp(prefix="banana-test-"))

os.environ["BANANA_DATA"] = str(_BASE / "data")
os.environ["BANANA_DB"] = str(_BASE / "data" / "test.db")
os.environ["BANANA_BACKUPS"] = str(_BASE / "backups")
os.environ["BANANA_LOGS"] = str(_BASE / "logs")
os.environ["BANANA_ENV"] = "dev"

# The household's day boundary is America/New_York, not the runner's UTC clock. Pin it
# once, before any test module computes TODAY, so a run that starts at 04:59 UTC cannot
# cross midnight halfway through and leave test constants a day behind the app.
from app import db  # noqa: E402  (only valid after the BANANA_* paths above)

# BANANA_TEST_NOW ("2026-12-28T21:30", household wall time) pins the day for proof runs.
_FAKE_NOW = os.environ.get("BANANA_TEST_NOW")
if _FAKE_NOW:
    from datetime import datetime as _datetime

    _FROZEN_NOW = _datetime.fromisoformat(_FAKE_NOW)
else:
    _FROZEN_NOW = db.local_now()
db.local_now = lambda: _FROZEN_NOW  # type: ignore[assignment]


# ---------------------------------------------------------------- edition markers
def pytest_collection_modifyitems(config, items):
    """Skip the tests that belong to the other product; every other test runs in both."""
    import pytest

    from app import config as app_config

    other = "desktop" if app_config.EDITION == "home" else "home"
    marker = f"{other}_only"
    skip = pytest.mark.skip(reason=f"{marker}: this run is BANANA_EDITION={app_config.EDITION}")
    for item in items:
        if marker in item.keywords:
            item.add_marker(skip)
