# Deploying

Two products, one tree.

## Home edition (this household's server)

The running app is a release export of a git tag, not a working copy:

```
/root/banana-stand-home/current      -> releases/<version>      (the code)
/root/banana-stand-home/venv                                     (the interpreter)
/root/banana-stand-home/deploy.env                               (paths, no secrets)
/root/banana-stand/{data,secret,.env,backups,logs}               (what must never move)
```

Ship a change:

```bash
cd /root/banana-stand-repo
git tag -a v1.23.1 -m "..."        # or reuse an existing version during development
make deploy-home                   # = scripts/deploy_home.sh [version]
```

`scripts/deploy_home.sh` does, in this order:

1. installs `deploy/banana-stand*.service|timer` into `/etc/systemd/system` and reloads
   systemd when they changed (so this one command is the whole cutover);
2. exports the tag into `releases/<version>` and copies the private extension
   (`/root/banana-stand-home-ext/chat`) into `app/ext/chat`;
3. ensures the venv can import the dependencies (installs `requirements.txt` if not);
4. runs `db.migrate()` against a **copy** of the live database, checks integrity and that
   the key still opens every stored bank token, and stops if either fails;
5. backs up the live database **and** the token key (`maintenance.backup_to()`), verifies it;
6. migrates the live database;
7. moves `current`, points `/usr/local/bin/banana` at the release, restarts
   `banana-stand.service`, and checks `/healthz`, `/login` and `/`;
8. on any failure after the switch, puts the previous release back and restarts.

Never edit a file in `releases/<version>`: the next deploy overwrites the directory.

## Rolling back

```bash
/root/ROLLBACK.sh
```

Restores the saved pre-unify units from `banana-stand-home/rollback/units`, repoints the
`banana` CLI, reloads, restarts and proves `/healthz` + `/login`. Migrations 018–021 are
additive, so the older code runs correctly on the migrated database. The old tree
`/root/banana-stand` is the rollback target for seven days after a cutover.

## Timers

`sync`, `quotes`, `market`, `btc`, `networth`, `maintain`, `backup` — all run from
`current`, all read `deploy.env` for paths and `banana-stand/.env` for credentials. Start
one by hand with `systemctl start banana-stand-backup` and read
`journalctl -u banana-stand-backup -n 20`; a non-zero exit is reported per job (a dead Plaid
Item fails `sync`/`market` on purpose, so it cannot be missed).

## Desktop edition

Unchanged: `python -m PyInstaller BananaStand.spec` + `BananaStand.iss`, driven by
`.github/workflows/build.yml` on a tag. The edition defaults to `desktop` when
`BANANA_EDITION` is unset, so the installer needs no new setting.

## Tests

```bash
make test-all     # the whole suite once per edition — what CI runs as a matrix
```
