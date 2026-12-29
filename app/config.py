"""Application settings and paths. Environment overrides keep tests isolated."""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader: existing environment wins, comments and blanks ignored."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# BANANA_ENV_FILE lets a deployment keep the only .env outside the checkout: the home
# edition runs from a release directory while the secrets stay with the data.
_load_dotenv(Path(os.environ.get("BANANA_ENV_FILE") or (BASE_DIR / ".env")))

APP_NAME = "The Banana Stand"
APP_SLUG = "banana-stand"
VERSION = "1.31.0"  # keep in step with the release tag; CI fails a tag that disagrees
# The bell shows "what is new" until this key has been acknowledged. It is not the
# release version: a 2.0.1 fix release must not re-announce 2.0.
WHATS_NEW_KEY = "2.0"

# --------------------------------------------------------------- editions
# One codebase, two products. The edition decides which optional surfaces exist; it
# never decides how money is calculated, how a migration runs or how a login works.
EDITION = (os.environ.get("BANANA_EDITION", "desktop") or "desktop").strip().lower()
if EDITION not in {"home", "desktop"}:
    EDITION = "desktop"

_EDITION_FEATURES = {
    # home = the always-on household server behind the tailnet.
    "home": {
        "setup_wizard": False,      # the household exists; no first-run flow
        "recovery_kit": True,       # the key exports to a passphrase-wrapped kit
        "updater": False,           # updates arrive by git + systemd, not an installer
        "bank_keys_screen": False,  # Plaid keys live in the server's .env
        "desktop_lan": False,       # the tailnet is the network, not a LAN address
        "systemd_timers": True,     # sync/quotes/market/btc/networth/maintain/backup
        "login_prefill": True,      # one household, one handle: prefill the sign-in name
        "chat": False,              # set by the extension loader (private, not shipped)
    },
    # desktop = the Windows product a household installs for itself.
    "desktop": {
        "setup_wizard": True,
        "recovery_kit": True,
        "updater": True,
        "bank_keys_screen": True,
        "desktop_lan": True,
        "systemd_timers": False,    # the in-process scheduler instead
        "login_prefill": False,
        "chat": False,
    },
}

# Private extensions are deployed into app/ext/ (never committed). The public
# repository ships the loader and an empty package.
EXT_DIR = Path(os.environ.get("BANANA_EXT_DIR") or (BASE_DIR / "app" / "ext"))
EXTENSIONS = tuple(
    part.strip().lower()
    for part in (os.environ.get("BANANA_EXTENSIONS", "") or "").split(",")
    if part.strip()
)


def features() -> dict:
    """The template/router switches for this edition (chat also needs the extension)."""
    out = dict(_EDITION_FEATURES[EDITION])
    out["chat"] = chat_enabled()
    return out


def patch_features(**kwargs) -> None:
    """Tests and the extension loader flip one switch without changing the edition."""
    _EDITION_FEATURES[EDITION].update(kwargs)


def chat_enabled() -> bool:
    return "chat" in EXTENSIONS and (EXT_DIR / "chat" / "__init__.py").exists()


# Guard: a pytest run that skipped tests/conftest.py has no BANANA_DATA set and would
# otherwise point at the live database (the test fixture deletes DB_PATH before migrating).
if "pytest" in sys.modules and not os.environ.get("BANANA_DATA"):
    raise RuntimeError(
        "Refusing to run the app against the live database under pytest. "
        "Run tests from the repo root (tests/conftest.py sets BANANA_DATA), never a file elsewhere."
    )

DATA_DIR = Path(os.environ.get("BANANA_DATA", BASE_DIR / "data"))
DB_PATH = Path(os.environ.get("BANANA_DB", DATA_DIR / "banana-stand.db"))
BACKUP_DIR = Path(os.environ.get("BANANA_BACKUPS", BASE_DIR / "backups"))
LOG_DIR = Path(os.environ.get("BANANA_LOGS", BASE_DIR / "logs"))
SECRET_DIR = Path(os.environ.get("BANANA_SECRETS", BASE_DIR / "secret"))
MIGRATIONS_DIR = BASE_DIR / "migrations"
TEMPLATES_DIR = BASE_DIR / "app" / "templates"
STATIC_DIR = BASE_DIR / "app" / "static"


def _static_stamp() -> int:
    """Newest mtime under static/, so a CSS/JS edit busts the browser cache even
    when VERSION has not been bumped yet."""
    try:
        return int(max(f.stat().st_mtime for f in STATIC_DIR.rglob("*") if f.is_file()))
    except (OSError, ValueError):
        return 0


ASSET_V = f"{VERSION}-{_static_stamp()}"

TIMEZONE = "America/New_York"
SESSION_DAYS = 30
REMEMBER_DAYS = 365
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_MINUTES = 15
# The home edition holds the real household's ledger and keeps the longer floor it has
# always enforced; a self-installed desktop copy keeps the documented 8.
MIN_PASSWORD_LENGTH = 12 if EDITION == "home" else 8

PLAID_CLIENT_ID = os.environ.get("PLAID_CLIENT_ID", "").strip()
PLAID_SECRET = os.environ.get("PLAID_SECRET", "").strip()
PLAID_ENV = os.environ.get("PLAID_ENV", "sandbox").strip().lower()
PLAID_MAX_ITEMS = int(os.environ.get("PLAID_MAX_ITEMS", "10") or 10)

for _d in (DATA_DIR, BACKUP_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def is_production() -> bool:
    return os.environ.get("BANANA_ENV", "dev").lower() == "production"
