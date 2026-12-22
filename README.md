# urbackup-verify

A sidecar for [uroni/urbackup-server-docker](https://github.com/uroni/urbackup-server-docker) that watches your backups, notifies you through
[ntfy](https://ntfy.sh), and proves the backup artifacts are actually usable.

UrBackup tells you a backup job finished. It does not tell you whether the Postgres dump inside it loads, whether a config file got truncated, or whether
a restore would succeed. This stack adds that:

- **Low-priority ntfy** when a file or image backup completes cleanly, with free space on the backup volume and per-host stored backup counts.
- **High-priority ntfy** when a backup reports failure, when content verification fails, when a client is stale, or when a scheduled restore
  drill fails.
- **Fast validation** after every completed backup: structure, file presence, config parsing, dump format and integrity; no database engines involved.
- **Monthly restore drill**: restores flat files, configs and every dump into scratch locations (throwaway Postgres/MariaDB containers, in-process
  SQLite), queries the result, then cleans up.

The server container itself is unmodified; everything here is additional containers and scripts.

## Contents

- [Quick start](#quick-start)
- [The manifest](#the-manifest)
- [Notifications](#notifications)
- [Verification](#what-the-verify-checks-do)
- [Restore drill](#restore-drill)
- [CLI usage](#cli-usage)
- [Configuration reference](#configuration-reference)
- [Scheduling](#scheduling)
- [Trust boundaries and limitations](#trust-boundaries-and-limitations)
- [Troubleshooting](#troubleshooting)

Two processes run inside `ubverify`:

- `ubnotify.py` polls the UrBackup API, sends notifications, and starts verification when a backup timestamp advances. It also runs the monthly
  drill in a background thread.
- `ubverify.py` is the one-shot worker (also usable by hand or from CI). It reads the backup tree on disk directly; UrBackup file backups are plain
  files and hardlinks, no database or engine needed for the fast loop.

## Quick start

1. **Download the compose file and example configs**:

   ```bash
   mkdir -p /opt/urbackup # make sure theres plenty of room here for restore drills!
   wget -o /opt/urbackup/docker-compose.yml https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/docker-compose.yml
   wget -o /opt/urbackup/ubverify.env https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/ubverify.env.example
   wget -o /opt/urbackup/manifest.json https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/manifest.json.example
   chmod 600 /opt/urbackup/ubverify.env
   ```

2. **Describe your hosts** in `/opt/urbackup/manifest.json` (or switch to the directory layout, `MANIFEST=/opt/ubverify/hosts`, if you want more
   flexibility). Start with `print-config` and `verify` against one host until the globs match what UrBackup actually wrote:

   ```bash
   docker run --rm ghcr.io/ch604/ubverify:latest \
     python3 /opt/ubverify/ubverify.py print-config --client host-a
   docker run --rm ghcr.io/ch604/ubverify:latest \
     python3 /opt/ubverify/ubverify.py verify --client host-a
   ```

   More information in [the manifest docs](#the-manifest) below.

3. **Bring up the stack**:

   ```bash
   docker compose up -d
   docker compose logs -f ubverify
   ```

   The first run seeds tracking state from the current backup list and does not notify for past backups. Notifications start with the next completed backup.

4. **Run one drill by hand** before trusting the schedule:

   ```bash
   docker exec -ti ubverify \
     python3 /opt/ubverify/ubverify.py drill --client host-a --keep-workdir
   ```

## The manifest

The manifest says what a good backup looks like for each client: which files must exist, which configs must parse, where the Postgres/MariaDB/SQLite dumps
live, and which container images the drill uses. It is **validated strictly.** Unknown keys, wrong types, non-array list fields and non-relative
glob patterns are rejected with a message, and the run exits with status `2`.

Full reference, including the glob rules at [`manifest.md`](manifest.md).

The short version:

- `--manifest PATH` takes a single JSON file (`defaults` + `hosts`) or a directory (`defaults.json`, `<client>.json`).
- Per-host sections deep-merge over defaults; objects merge per key (one dump kind, one image), arrays and scalars replace wholesale.
- `[]` (or an absent key) disables that check.
- Patterns are relative to `/backups/<client>/<YYMMDD-HHMM>/`, use `/` separators, and must end in `/**/*` to match files at any depth. `/**`
  matches directories only and is rejected.
- Exit status: `0` passed, `1` check failures, `2` manifest invalid.

## Notifications

All notifications go to one ntfy topic (`NTFY_URL/TOPIC`, default `https://ntfy.sh`), with `Authorization: Bearer $NTFY_TOKEN` when a token is
set.

**Low priority** on a clean completed backup (file or image timestamp advanced):

- host name, backup type and timestamp;
- free disk space on the backup volume;
- number of stored file backups and image backups for that host;
- the verification verdict for file backups (pass count / failure count).

**High priority** on:

- UrBackup reporting `file_ok` or `image_ok` false;
- any `ubverify.py verify` failure for the affected host;
- a restore drill failure;
- a client with no new backup for longer than `STALE_DAYS`;
- the drill being older than `DRILL_MAX_AGE_DAYS` (reminder / failure);
- the poller being unable to reach the UrBackup API for 6 hours.

Notification failures are logged and never stop the daemon.

## What the verify checks do

`ubverify.py verify` adds one result per check to the run and to the JUnit XML report.

| Group | Check | Passes when |
| --- | --- | --- |
| `structure` | `backup selected` | the chosen `<YYMMDD-HHMM>` directory exists |
| `structure` | `required <pattern>` | at least one **file** matches each `required` pattern |
| `files` | `flat files non-empty` | `flat_files` matches at least one file and none is 0 bytes; reports file count and total MiB |
| `files` | `flat files freshness` | newest matched file is within `max_age_days` (warn, not fail) |
| `configs` | `configs valid` | files exist, none is empty, and syntax for `.json`/`.toml`/`.ini`/`.cfg`/`.yaml`/`.yml`/`.xml` files parse |
| `dumps` | `postgres <file>` | custom format (`PGDMP`) lists ≥1 `TABLE` under `pg_restore --list`; plain SQL contains `CREATE TABLE` |
| `dumps` | `mariadb <file>` | `MariaDB dump` header, `CREATE TABLE`, and `Dump completed` trailer |
| `dumps` | `sqlite <file>` | binary DB passes `PRAGMA integrity_check` with ≥1 table; text `.dump` contains `CREATE TABLE` |

Notes:

- A file matched by a dump glob that does not meet its check fails. Keep dump globs specific to that kind.
- Files are checked for freshness with a warning instead of a failure. This is good for upload directories where regular new files are expected.
- `.gz` files are decompressed transparently for checks and for the drill.
- Config files are checked for a NUL byte in the header (binary file with a config extension) before parsing.
- Checks that are disabled (`[]`, `null`, or absent) are skipped with a log line and produce no result. Nothing is treated as "passed by default".

`--pick latest|oldest` selects which backup to inspect. `--min-age MIN` (default 10) skips a backup whose directory was modified within the last
`MIN` minutes so a still-running backup is not verified mid-write; if none is old enough, the latest is used anyway.

## Restore drill

`ubverify.py drill` is the "can we actually get the data back" check:

1. **Files and configs:** every file matched by `flat_files` and `configs` is copied to a scratch directory under `DRILL_DIR`, checksummed against
   the source (SHA-256), and the copied configs are parsed again.
2. **Postgres:** each dump matched by `dumps.postgres` is restored into a throwaway container from `images.postgres`; custom format via
   `pg_restore --exit-on-error`, plain SQL via `psql -v ON_ERROR_STOP=1`; then the count of non-system tables must be > 0.
3. **MariaDB:** same shape, `images.mariadb`, `mariadb -uroot` import, table count in `drill` database must be > 0.
4. **SQLite:** binary databases are opened read-only and integrity-checked; text `.dump` files are loaded into a scratch DB with `executescript`, then
   integrity-checked and queried.

Every container is removed in a `finally` block, and the scratch work directory is deleted unless `--keep-workdir` is given. Failures are reported
per file and never abort the rest of the drill, so one ntfy shows every problem.

The drill needs `docker` CLI and access to the Docker socket. If docker is not available it fails that check with a clear message rather than reporting
success. The monthly drill is scheduled by `ubnotify.py`: if `DRILL_ENABLE=1` and `STATE_DIR/last_drill.json` is older than `DRILL_MAX_AGE_DAYS` (default
35), it drills every host in a background thread, sends one ntfy (low on success, high on failure), and retries daily after a failure.

## CLI usage

Pipe these into your docker container with `docker exec -ti ubverify` before the `python3` command string.

```bash
python3 ubverify.py verify  [--client NAME] [--manifest PATH] [--pick latest|oldest]
                            [--min-age MIN] [--junit PATH] [--no-notify]
python3 ubverify.py drill   [--client NAME] [--manifest PATH] [--pick latest|oldest]
                            [--keep-workdir] [--junit PATH] [--no-notify]
python3 ubverify.py print-config [--client NAME] [--manifest PATH]
```

- Without `--client`, every client directory under `BACKUP_ROOT` is processed. Hidden directories, symlinks, and UrBackup's server-internal
  directories (`urbackup`, `urbackup_tmp_files`, `clients`) are excluded; the `IGNORE_CLIENT_DIRS` env var adds further names to that exclusion list.
- `--client` names the client directory under `/backups` exactly and bypasses discovery.
- `--junit PATH` writes XML to a fixed path (honoured only with a single client); otherwise reports are written to
  `REPORT_DIR/junit-<action>-<client>.xml`. The XML has one test case per check, grouped as `ubverify.<action>.<group>`.
- `--no-notify` suppresses the failure ntfy (CI use).
- `print-config` prints the resolved, merged manifest for each client and validates it. It is the fastest way to see what the verifier will do.

## Configuration reference

### Compose services

`urbackup`: the server, from `uroni/urbackup-server-docker`.

`ubverify`: the verification script. The docker image needs these mounts for full functionality:

| Container path | Source | Mode | Purpose |
| --- | --- | --- | --- |
| `/backups` | your UrBackup backup storage | `ro` | verify and drill read the tree directly, and calculate disk usage |
| `/var/run/docker.sock` | host socket | `ro` | create throwaway DB containers during the drill |
| `/opt/ubverify/manifest.json` (or `/opt/ubverify/hosts`) | `./manifest.json` (or `./hosts`) | `bind,ro` (or `ro`) | manifest file or folder |
| `/state` | volume `ubverify-state` | `rw` | tracking state, `last_drill.json` |
| `/reports` | `./reports` | `rw` | JUnit XML |
| `/drill` | tmpfs | `rw` | scratch space for the drill |

### Environment variables

Set in `ubverify.env` and passed via `env_file:`. Portainer users should integrate these into their stack env file instead.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BACKUP_ROOT` | `/backups` | root of the backup tree: `<root>/<client>/<YYMMDD-HHMM>/` |
| `MANIFEST` | `/opt/ubverify/manifest.json` | manifest file or directory; `--manifest` overrides |
| `IGNORE_CLIENT_DIRS` | *(unset)* | comma-separated extra directory names under `BACKUP_ROOT` to treat as server-internal rather than clients |
| `MIN_AGE_MIN` | 10 | time (in minutes) backup directory must be untouched before it counts as settled |
| `DRILL_MAX_AGE_DAYS` | 35 | maximum age (in days) of the last drill before it is considered overdue |
| `STALE_DAYS` | 3 | age (in days) after which a client with no new backup alerts |
| `DRILL_ENABLE` | 0 | change to `1` to run monthly drills from the daemon |
| `NTFY_URL` | `https://ntfy.sh` | ntfy server base URL |
| `NTFY_TOPIC` | *(unset)* | ntfy topic; leave unset to disable notifications |
| `NTFY_TOKEN` | *(unset)* | bearer token for protected topics |
| `URBACKUP_API` | `http://127.0.0.1:55414` | UrBackup API base URL |
| `URBACKUP_USER` / `URBACKUP_PASS` | *(unset)* | API credentials; anonymous login is tried first, an admin account is the reliable path |
| `POLL_SECONDS` | 60 | API poll interval (in seconds) |
| `DUMP_TS_PATTERN` | *(unset)* | regex timestamp format for parsing database backups. Default matches output of `date -u -Iseconds`. |

Some variables do not need to be customized, but are exposed anyway:

| Variable | Default | Meaning |
| --- | --- | --- | --- |
| `STATE_DIR` | `/state` | tracking state and `last_drill.json` |
| `DRILL_DIR` | `/drill` | scratch directory for the drill |
| `REPORT_DIR` | `/reports` | JUnit output directory |
| `BACKUP_TS_PATTERN` | `^\d{6}-\d{4}$` | timestamp format for UrBackup client folders |

## Scheduling

The container schedules itself; nothing external is required.

- **Fast loop:** `ubnotify` polls UrBackup's API. When a host's file or image backup timestamp advances and the backup is clean, it sends the low-priority
  notice and runs `verify` for that host before reporting.
- **Stale checks:** each poll cycle also checks for clients past `STALE_DAYS` and for an overdue drill.
- **Slow loop:** with `DRILL_ENABLE=1`, the monthly drill runs in a background thread so polling continues while Postgres and MariaDB containers
  start up. A failed drill retries daily; a successful one updates `last_drill.json` and one ntfy is sent per drill run.

## Trust boundaries and limitations

- The backup tree is treated as **data, not instructions**. The verifier only parses it. Config files are fed to `json`/`tomllib`/`configparser`/`yaml`
  and never executed. `sqlite` dump text is loaded with `executescript` into a scratch database. SQLite SQL cannot call out of the file, but it can
  create large tables, so the drill volume should have headroom.
- The dump globs are the verifier's weakest point on a new host: a pattern that matches nothing is a failure, but a pattern that matches *the wrong
  file* fails the format check for that file (which is loud, not silent).
- `ubverify` writes only to `/state`, `/reports` and `DRILL_DIR`. It does not touch the backup tree and has no write access to it.
- The ntfy token and UrBackup password sit in `ubverify.env`; keep it `chmod 600` and out of version control. Prefer a topic on your own ntfy
  server or a token-protected one for anything with hostnames.
- Verification does not prove *application-level* correctness. A dump with tables and rows restores, but only your own application checks prove the
  data is the right data. Add a host-specific shell check or a CI job if you need that.

## Troubleshooting

- `required <pattern>: 0 file(s)` although the directory has files
  - The pattern matched directories, not files. `dir/**` yields directories only; use `dir/**/*`. The verifier rejects `/**` patterns outright. To
    see where files actually landed:

     ```bash
     docker compose run --rm ubverify sh -lc 'find /backups/<client> -maxdepth 4 | head -50'
     ```

- A phantom client like `urbackup` or `clients` shows up in `print-config` / verify output
  - Those are the server's own storage-internal directories: `urbackup` holds server metadata, `urbackup_tmp_files` is a staging area, and `clients`
    holds symlinks to each client's most recent backup. They are excluded automatically. If something else server-internal appears, add its name to
    `IGNORE_CLIENT_DIRS` in `ubverify.env` (comma-separated).

- Manifest errors on startup
  - The log lists every problem at once, e.g. `hosts.host-b.flat_files: must be a JSON array of glob strings, got str; use [] to disable`. JSON `"[]"` is
    a string, not an empty list; write `[]` unquoted or `null`.

- `manifest not found` / wrong host name
  - The client key must match the directory name under `/backups` exactly. `print-config` without `--client` lists what the verifier sees.

- No notifications
  - `NTFY_TOPIC` unset disables them silently; check `ubverify.env` is actually passed. On first start no notice is sent until the next completed backup
    by design. `docker compose logs ubverify` shows `ntfy publish failed` with the HTTP error.

- Drill fails with `docker CLI not found`
  - The image installs the docker CLI; the container also needs `/var/run/docker.sock` mounted. Check the mount and that the host's socket group allows
    access.

- Drill containers left behind
  - Names start with `ubv-pg-` / `ubv-ma-`. The script removes them in a `finally` block; on SIGKILL they can linger. Run
    `docker rm -f $(docker ps -aq --filter name=ubv-)`.

- API attribute errors from `ubnotify`
  - Field names in the wrapper's usage response (`lastbackup`, `lastbackup_image`, `file_ok`, `image_ok`, `files`/`images`) can differ between versions.
    The log shows which field failed; rename it in `poll_once`.
