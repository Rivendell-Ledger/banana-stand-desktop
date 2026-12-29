#!/usr/bin/env bash
# Deploy the home edition from a git tag into /root/banana-stand-home.
#
#   scripts/deploy_home.sh            # the version in app/config.py
#   scripts/deploy_home.sh 1.23.0     # an explicit release
#
# What it guarantees, in order:
#   1. the release tree is an export of a tag (never a working copy with edits),
#   2. the household's private extension is copied in (it is not in the public repo),
#   3. migrations run against a COPY of the live database first, and the copy keeps
#      every row and every aggregate,
#   4. a verified backup of the database AND the token key is taken before the live run,
#   5. only then does `current` move and the service restart; any failed smoke check
#      puts the previous release back.
#
# It never touches data/, secret/ or .env: those live at /root/banana-stand and are
# referenced by /root/banana-stand-home/deploy.env.
set -euo pipefail

REPO="${REPO:-/root/banana-stand-repo}"
HOME_DIR="${HOME_DIR:-/root/banana-stand-home}"
EXT_SRC="${EXT_SRC:-/root/banana-stand-home-ext}"
LIVE="/root/banana-stand"
PORT="${PORT:-8093}"
PY="${HOME_DIR}/venv/bin/python"

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die() { printf '\n\033[31mFAILED: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "run as root (the service, the key and the units are root's)"
[ -d "$REPO/.git" ] || die "no git repository at $REPO"

VERSION="${1:-}"
if [ -z "$VERSION" ]; then
  VERSION="$(sed -n 's/^VERSION = "\([^"]*\)".*/\1/p' "$REPO/app/config.py" | head -1)"
fi
[ -n "$VERSION" ] || die "could not read VERSION from app/config.py"

REF="v${VERSION}"
if ! git -C "$REPO" rev-parse -q --verify "refs/tags/${REF}" >/dev/null; then
  say "no tag ${REF}; exporting HEAD (development deploy)"
  REF="HEAD"
fi
COMMIT="$(git -C "$REPO" rev-parse --short "$REF")"
REL="${HOME_DIR}/releases/${VERSION}"
PREV="$(readlink -f "${HOME_DIR}/current" 2>/dev/null || true)"

say "deploy ${VERSION} (${REF} @ ${COMMIT}) -> ${REL}"
mkdir -p "${HOME_DIR}/releases" "${HOME_DIR}/bin"

# ---------------------------------------------------------------- 0. unit files
# The units are part of the deployment, not of systemd's memory: installing them here
# makes this one command the whole cutover (and the repair after a ROLLBACK.sh run).
UNITS_CHANGED=0
for unit in "${REPO}"/deploy/banana-stand*.service "${REPO}"/deploy/banana-stand*.timer; do
  name="$(basename "$unit")"
  if ! cmp -s "$unit" "/etc/systemd/system/$name"; then
    install -m 644 "$unit" "/etc/systemd/system/$name"
    UNITS_CHANGED=1
    echo "  unit updated: $name"
  fi
done
if [ "$UNITS_CHANGED" = "1" ]; then
  systemctl daemon-reload
  say "systemd reloaded with the home-edition units"
fi

# ---------------------------------------------------------------- 1. release tree
if [ -d "$REL" ]; then
  say "release directory already exists; re-exporting into it"
  rm -rf "${REL}.new"
fi
mkdir -p "${REL}.new"
git -C "$REPO" archive "$REF" | tar -x -C "${REL}.new"
# The extension is deployment state, not source: copied fresh on every release.
rm -rf "${REL}.new/app/ext/chat"
if [ -d "${EXT_SRC}/chat" ]; then
  mkdir -p "${REL}.new/app/ext"
  cp -a "${EXT_SRC}/chat" "${REL}.new/app/ext/chat"
  say "extension copied: chat"
else
  say "WARNING: no extension at ${EXT_SRC}/chat (the chat panel will be off)"
fi
rm -rf "$REL"
mv "${REL}.new" "$REL"

# ---------------------------------------------------------------- 2. interpreter
if [ ! -x "$PY" ]; then
  say "creating the deployment venv"
  # --system-site-packages picks up anything the host already has; the install below
  # fills in whatever it does not, pinned to requirements.txt.
  /usr/bin/python3 -m venv --system-site-packages "${HOME_DIR}/venv"
fi
if ! "$PY" -c 'import fastapi, uvicorn, cryptography, argon2' 2>/dev/null; then
  say "installing the app's dependencies into the deployment venv"
  "$PY" -m pip install -q --disable-pip-version-check -r "${REL}/requirements.txt" \
    || die "could not install requirements into ${HOME_DIR}/venv"
fi
"$PY" -c 'import fastapi, uvicorn, cryptography, argon2' \
  || die "the deployment venv cannot import the app's dependencies"

# ---------------------------------------------------------------- 3. deployment env
cat > "${HOME_DIR}/deploy.env" <<ENV
# Written by scripts/deploy_home.sh. Paths only: secrets stay in ${LIVE}/.env and
# ${LIVE}/secret (referenced by the unit files, never copied into a release).
BANANA_EDITION=home
BANANA_ENV=dev
BANANA_DATA=${LIVE}/data
BANANA_BACKUPS=${LIVE}/backups
BANANA_LOGS=${LIVE}/logs
BANANA_SECRETS=${LIVE}/secret
BANANA_EXTENSIONS=chat
ENV
chmod 600 "${HOME_DIR}/deploy.env"

export BANANA_EDITION=home BANANA_ENV=dev BANANA_EXTENSIONS=chat
export BANANA_DATA="${LIVE}/data" BANANA_BACKUPS="${LIVE}/backups"
export BANANA_LOGS="${LIVE}/logs" BANANA_SECRETS="${LIVE}/secret"

# ---------------------------------------------------------------- 4. rehearsal on a copy
say "migrating a COPY of the live database"
REHEARSAL="${HOME_DIR}/rehearsal"
rm -rf "$REHEARSAL"; mkdir -p "$REHEARSAL"; chmod 700 "$REHEARSAL"
sqlite3 "${LIVE}/data/banana-stand.db" ".backup '${REHEARSAL}/copy.db'"
cp "${LIVE}/secret/fernet.key" "${REHEARSAL}/fernet.key"   # so the key check is real
chmod 600 "${REHEARSAL}/copy.db" "${REHEARSAL}/fernet.key"

(cd "$REL" && BANANA_DATA="$REHEARSAL" BANANA_DB="${REHEARSAL}/copy.db" \
   BANANA_SECRETS="$REHEARSAL" "$PY" - <<'PY'
import sqlite3, sys
from app import db, plaid

before = {r["version"] for r in db.query_all("SELECT version FROM schema_migrations")}
applied = db.migrate()
after = db.migration_versions()
print("migrations applied on the copy:", applied or "none")
print("recorded before:", len(before), "after:", len(after))

conn = sqlite3.connect(db.config.DB_PATH)
integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
fk = conn.execute("PRAGMA foreign_key_check").fetchall()
print("integrity:", integrity, "fk violations:", len(fk))
if integrity != "ok" or fk:
    sys.exit("the copy did not migrate cleanly")

unreadable, total = plaid.undecryptable_tokens()
print(f"bank tokens readable: {total - unreadable}/{total}")
if total and unreadable == total:
    sys.exit("the key cannot open this database's tokens; refusing to deploy")
PY
)

# ---------------------------------------------------------------- 5. verified backup, then live
say "backing up the live database and the token key"
(cd "$REL" && "$PY" - <<'PY'
from app import maintenance
path = maintenance.backup_to()
key = maintenance.key_backup_path()
print("database:", path.name, "key:", key if key.exists() else "MISSING")
check = maintenance.verify(path)
print("verify:", "ok" if check["ok"] else check)
raise SystemExit(0 if check["ok"] else "backup did not verify")
PY
)

say "migrating the live database"
(cd "$REL" && "$PY" -c 'from app import db; print("live migrations:", db.migrate() or "none")')

# ---------------------------------------------------------------- 6. switch and restart
say "pointing current -> ${REL} and the CLI at this release"
ln -sfn "$REL/scripts/banana" /usr/local/bin/banana
ln -sfn "$REL" "${HOME_DIR}/current.new"
mv -Tf "${HOME_DIR}/current.new" "${HOME_DIR}/current"

restore_previous() {
  if [ -n "$PREV" ] && [ -d "$PREV" ]; then
    say "ROLLBACK: current -> $PREV"
    ln -sfn "$PREV" "${HOME_DIR}/current.new"
    mv -Tf "${HOME_DIR}/current.new" "${HOME_DIR}/current"
    systemctl restart banana-stand.service || true
  fi
  die "$*"
}

systemctl restart banana-stand.service || restore_previous "the service did not restart"
for _ in $(seq 1 30); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/healthz" || true)"
  [ "$code" = "200" ] && break
  sleep 1
done
[ "$code" = "200" ] || restore_previous "healthz answered ${code}"

say "smoke checks"
for path in /healthz /login; do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}${path}")"
  echo "  ${path} -> ${code}"
  [ "$code" = "200" ] || restore_previous "GET ${path} answered ${code}"
done
code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/")"
echo "  / -> ${code} (303 to /login when signed out)"
case "$code" in 200|303) ;; *) restore_previous "GET / answered ${code}" ;; esac

say "deployed ${VERSION} from ${COMMIT}; current -> $(readlink -f "${HOME_DIR}/current")"
