# urbackup-verify

A sidecar for [uroni/urbackup-server-docker](https://github.com/uroni/urbackup-server-docker)
that watches your backups, notifies you through [ntfy](https://ntfy.sh), and proves the
backup artifacts are actually usable.

UrBackup tells you a backup job finished. It does not tell you whether the Postgres dump
inside it loads, whether a config file got truncated, or whether a restore would succeed.
This stack adds that:

- **Low-priority ntfy** when a file or image backup completes cleanly, with free space
  on the backup volume and the storage each host uses.
- **High-priority ntfy** when a backup reports failure, when content verification fails,
  when a client is stale, or when a scheduled restore drill fails.
- **Fast validation** after every completed backup: file presence, config and nginx
  syntax, dump format, completeness and age; no database engines involved.
- **Monthly restore drill**: restores flat files, configs and every dump into scratch
  locations (throwaway Postgres/MariaDB containers, in-process SQLite), queries the
  result, then cleans up.

The server container itself is unmodified; everything here is additional containers and
scripts.

The repo also has two optional extras:

- [`ub_multiline.js`](ub_multiline.md), a browser script that makes long path lists in
  the UrBackup web interface easier to edit;
- [`urbackup_prefilebackup`](urbackup_prefilebackup.md), a script for your **clients**
  that dumps gzipped Postgres, MariaDB and SQLite databases right before each backup,
  with file names that the verifier understands. If you use this script, then reference
  the recommended globs in the link in this bullet point for your manifest file.

## Contents

- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [The manifest](#the-manifest)
- [Required list from server settings](#required-list-from-server-settings)
- [Notifications](#notifications)
- [Verification](#what-the-verify-checks-do)
- [Restore drill](#restore-drill)
- [CLI usage](#cli-usage)
- [Configuration reference](#configuration-reference)
- [Scheduling](#scheduling)
- [Trust boundaries and limitations](#trust-boundaries-and-limitations)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## How it works

The `ubverify` image ships three files under `/opt/ubverify`:

- `ubcommon.py` is the shared library: environment configuration, manifest loading and validation,
  backup/dump discovery helpers, the result model, ntfy publishing, and the UrBackup API
  client.
- `ubnotify.py` polls the UrBackup API, sends notifications, and starts verification when
  a backup timestamp advances. It also runs the monthly drill in a background thread.
- `ubverify.py` is the one-shot worker (also usable by hand or from CI). It reads the backup
  tree on disk directly; UrBackup file backups are plain files and hardlinks, no database
  or engine needed for the fast loop.

## Quick start

You need Docker with the compose plugin on the UrBackup server, and at least one client
with a finished **file** backup.

1. **Download the compose file and the sample manifest:**

   ```bash
   mkdir -p /opt/ubverify && cd /opt/ubverify
   wget https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/docker-compose.yml
   wget -O manifest.json https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/manifest.json.example
   ```

2. **Edit `docker-compose.yml`:**

   - If UrBackup already runs elsewhere, remove the `urbackup` service, the `depends_on`
     of `ubverify`, and point `URBACKUP_API` to your server.
   - Replace every `/path/to/...`. Both services must use the same backup folder. Give
     `/restore-drill` room for the largest set of files and dumps of a single client.
   - Set `URBACKUP_USER` and `URBACKUP_PASS` to an UrBackup admin account.
   - Set `NTFY_TOPIC` to a unique name and subscribe to it in the ntfy app. Topics on
     `ntfy.sh` are public, so use a token or your own server for anything sensitive.
   - Set `TZ` to your time zone in both services.
   - The file contains passwords: `chmod 600 docker-compose.yml`.

3. **See what UrBackup wrote**, since the manifest has to match it:

   ```bash
   ls /path/to/your/backup/folder                  # one directory per client
   ls /path/to/your/backup/folder/<client>/        # one directory per backup
   ls /path/to/your/backup/folder/<client>/<YYMMDD-HHMM>/
   ```

   A directory may be stored under its full path (`home/db-backups/`) or only its last
   part (`db-backups/`), depending on what else the client backs up.

4. **Describe your hosts in `manifest.json`.** Rename the sample hosts to your client
   directory names, and delete what you do not need. A small manifest is a fine start:

   ```json
   {
     "hosts": {
       "my-client": {
         "required": ["etc/**/*", "db-backups/*"],
         "dumps": { "postgres": ["db-backups/*.psql.gz"] }
       }
     }
   }
   ```

   The [sample](manifest.json.example) covers three kinds of hosts:

   | Host | Shows |
   | --- | --- |
   | `host-a` | a Docker host that dumps its databases with [`urbackup_prefilebackup`](urbackup_prefilebackup.md) |
   | `host-b` | a web server with nginx configs, uploads and one MariaDB database |
   | `host-c` | plain files, without databases |

5. **Try it by hand** until the result is what you expect. This needs neither the API
   nor ntfy. Options go *before* the subcommand:

   ```bash
   alias ubtest='docker run --rm -v /path/to/your/backup/folder:/backups:ro \
     -v /opt/ubverify/manifest.json:/opt/ubverify/manifest.json:ro \
     ghcr.io/ch604/ubverify:latest python3 ubverify.py'
   ubtest --client my-client print-config   # the settings that apply to this client
   ubtest --client my-client verify         # check its latest backup
   ```

6. **Start the stack:**

   ```bash
   docker compose up -d
   docker compose logs -f ubverify
   ```

   The first poll only records the current backups. Notifications start with the next
   completed backup.

7. **Run one drill by hand** before trusting the schedule:

   ```bash
   docker exec -ti ubverify python3 ubverify.py --client my-client drill
   ```

   Add `--keep-workdir` after `drill` to look at the restored files afterwards.

## The manifest

The manifest says what a good backup looks like for each client: which files must exist,
which configs must parse, where the Postgres/MariaDB/SQLite dumps live, and which container
images the drill uses. It is **validated strictly.** Unknown keys, wrong types, non-array
list fields and non-relative glob patterns are rejected with a message, and the run exits
with status `2`.

Full reference, including the glob rules at [`manifest.md`](manifest.md).

The short version:

- `--manifest PATH` takes a single JSON file (`defaults` + `hosts`) or a directory (`defaults.json`,
  `<client>.json`).
- Per-host sections deep-merge over defaults; objects merge per key (one dump kind, one
  image), arrays and scalars replace wholesale.
- `[]` (or an absent key) disables that check. A pattern list that matches no file
  fails.
- Patterns are relative to `/backups/<client>/<YYMMDD-HHMM>/`, use `/` separators, and
  must end in `/**/*` to match files at any depth. A trailing `/**` is rejected.
- Exit status: `0` passed, `1` check failures, `2` manifest invalid.

## Required list from server settings

Hand-maintained `required` lists drift from what is actually configured in the UrBackup
UI. With `REQUIRED_FROM_SERVER=1` in the environment (off by default), both the daemon and
`ubverify.py` read the client's server-side
**Default directories to backup** setting (`default_dirs`, including group/global inheritance)
through the API and derive the `required` globs from it. For a single manual run, use
`--required-from-server`, or `--no-required-from-server` to override the environment:

```bash
docker exec -ti ubverify python3 ubverify.py \
  --client host-a --required-from-server verify
docker exec -ti ubverify python3 ubverify.py \
  --client host-a --required-from-server print-config
```

How the mapping works:

- It **replaces the manifest's `required` for that run only**. `flat_files`, `configs`,
  `nginx_configs` and `dumps` always come from the manifest, since those encode content
  intent, not just presence.
- Each configured path is mapped **from itself only**: recording `/home/db-backups/`
  yields a requirement for `home/db-backups/**/*`, never a synthesised `home/**/*`. The
  parent folder is only present in the snapshot if `/home/` is separately backed up.
- Storage layout depends on what else the client backs up. With only `/home/db-backups/`
  configured, the tree may be stored directly as `db-backups/` (`home/` is not in the backup),
  while a client that also backs up `/home/` stores `home/db-backups/`. Each entry is therefore
  probed against the selected backup, in order:
  1. `<rel>` exists as a file → exact pattern `<rel>`;
  2. `<rel>/` exists as a directory → `<rel>/**/*`;
  3. the basename alone exists as a file or directory → leaf pattern (parent stripped, reason
  logged);
  4. neither exists → the pattern `<rel>/**/*` is kept and fails the structure check loudly,
  showing which entry could not be located.
- Windows paths (`C:\...`) cannot be derived and are skipped with an error. Derived patterns
  pass the same strict validation as manifest patterns.
- The manifest's `required` is kept (with a log line) whenever the API is unreachable,
  `default_dirs` is empty (e.g. the directories are configured on the client itself, where
  the server cannot read them) or nothing is derivable. `print-config` with the flag shows
  the exact list that verify will use.
- With this enabled, `required` can be left out of the manifest, but it is then no longer
  there as a fallback. If a client ends up with no list at all, `verify` logs a `WARN` (also
  shown in `docker compose logs ubverify`) and runs the other checks. An explicit
  `"required": []` disables the check without a warning.

## Notifications

All notifications go to one ntfy topic (`NTFY_URL/TOPIC`, default `https://ntfy.sh`), with
`Authorization: Bearer $NTFY_TOKEN` when a token is set.

**Low priority** on a clean completed backup (file or image timestamp advanced):

- host name;
- free disk space on the backup volume;
- storage used by that host, split into files and images, from UrBackup's usage API;
- the verification verdict.

**High priority** on:

- UrBackup reporting `file_ok` or `image_ok` false;
- any `ubverify.py verify` failure for the affected host;
- a restore drill failure;
- a client with no new backup for longer than `STALE_DAYS`;
- the poller being unable to reach the UrBackup API for 6 hours.

Notification failures are logged and never stop the daemon.

## What the verify checks do

`ubverify.py verify` adds one result per check to the run and to the JUnit XML report. The
group element helps to identify related log lines.

| Group | Check | Passes when |
| --- | --- | --- |
| `structure` | `backup selected` | the chosen `<YYMMDD-HHMM>` directory exists |
| `structure` | `required <pattern>` | at least one **file** matches each `required` pattern (manifest, or derived from [server settings](#required-list-from-server-settings)) |
| `files` | `flat files non-empty` | `flat_files` matches at least one file and none is 0 bytes; reports file count and total MiB |
| `files` | `flat files freshness` | newest matched file is within `max_age_days` (warn, not fail) |
| `configs` | `configs valid` | files exist, none is empty, and syntax for `.json`/`.toml`/`.ini`/`.cfg`/`.yaml`/`.yml`/`.xml` files parse |
| `configs` | `nginx configs valid` | files matched by `nginx_configs` exist, none is empty, and all have valid nginx syntax |
| `dumps` | `postgres <file>` | custom format (`PGDMP`) lists ≥1 `TABLE` and `pg_restore` can read it to the end; plain SQL contains `CREATE TABLE` and the `dump complete` trailer |
| `dumps` | `mariadb <file>` | `MariaDB dump` header, `CREATE TABLE`, and `Dump completed` trailer |
| `dumps` | `sqlite <file>` | binary DB passes `PRAGMA integrity_check` with ≥1 table; text `.dump` contains `CREATE TABLE` and ends with `COMMIT;` |
| `dumps` | `<kind> dumps present` | reported as a failure when the configured globs match no file |
| `dumps` | `<kind> dump of <name> present` | reported as a failure when a database listed by name has no dump |
| `dumps` | `<kind> <file> freshness` | reported as a failure when the newest dump is more than `dump_max_age_days` (default 2) older than the backup |

Notes:

- A file matched by a dump glob that does not meet its check fails. Keep dump globs
  specific to that kind.
- Dump checks run against the **newest dump per database**, not every file the glob
  matched: the filename prefix (everything before the ISO timestamp) groups the files,
  and older ones are skipped with a log line. A file without a recognizable timestamp
  counts as a database of its own. The timestamp pattern is configurable with
  `DUMP_TS_PATTERN`.
- A 0-byte dump fails with an explicit `dump is empty (0 bytes)` message. This is a
  different failure from a truncated one, and usually a sign that the dump command
  failed on the client at backup time (see [troubleshooting](#troubleshooting)).
- If a dump job fails and leaves no file behind, the newest dump in the backup is an
  older one. The freshness check catches this. Raise `dump_max_age_days` in the manifest
  for hosts that dump less often than every two days.
- For plain-SQL dumps the `CREATE TABLE` probe scans the first `SCAN_LIMIT_MB` (default
  64, `0` for unlimited) of decompressed content; a failure hints at that limit. Large
  clusters whose alphabetically-earlier databases produce hundreds of MiB before the first
  `CREATE TABLE` may need the limit raised.
- Files are checked for freshness with a warning instead of a failure. This is good for
  upload directories where regular new files are expected.
- `.gz` files are detected by content, not extension, and decompressed transparently for
  checks and for the drill.
- Config files with other extensions only have to exist and not be empty.
- Config files are checked for a NUL byte in the header (binary file with a config
  extension) before parsing.
- nginx files are checked for syntax only: truncation, unbalanced braces or quotes, and
  an unterminated last directive. This is not `nginx -t`: includes, certificates,
  directive names and arguments are not checked. See [nginx configs](manifest.md#nginx-configs).
- Checks that are disabled (`[]` or absent) are skipped with a log line and produce no
  result. Nothing is treated as "passed by default".

`--pick latest|oldest` selects which backup to inspect. `--min-age MIN` (default 10) skips
a backup whose directory was modified within the last `MIN` minutes so a still-running
backup is not verified mid-write; if none is old enough, the latest is used anyway. The
daemon passes `--min-age 0` once UrBackup reports a file backup as complete, so the new
backup is the one that gets checked.

## Restore drill

`ubverify.py drill` is the "can we actually get the data back" check:

1. **Files and configs:** every file matched by `flat_files`, `configs` and
   `nginx_configs` is copied to a scratch directory under `/restore-drill`, checksummed
   against the source (SHA-256), and the copied configs are parsed again.
2. **Postgres:** each selected dump is restored into a throwaway
   container from `images.postgres` (custom format via `pg_restore`, plain SQL via `psql`)
   then the count of non-system tables across all databases must be > 0. Any SQL error
   fails the drill, except those expected in a fresh cluster (such as existing or missing
   roles). If one database needs another version or an extension (such as Immich with
   VectorChord), list it by name with its own
   [`test_image`](manifest.md#dumps-by-name).
3. **MariaDB:** same shape, `images.mariadb`, import via the `mariadb` client, count of
   non-system tables must be > 0.
4. **SQLite:** binary databases are opened read-only and integrity-checked; text `.dump`
   files are loaded into a scratch DB with `executescript`, then integrity-checked and
   queried.

As with verification, the drill restores only the newest dump per database. The containers
run without a network, since they accept passwordless logins. Every container is removed
in a `finally` block, and the scratch work directory is deleted unless
`--keep-workdir` is given. Failures are reported per file and never abort the rest of the
drill, so one ntfy shows every problem.

The drill needs `docker` CLI and access to the Docker socket. If docker is not available
it fails that check with a clear message rather than reporting success. The monthly drill
is scheduled by `ubnotify.py`: if `DRILL_ENABLE=1` and the last recorded drill (in
`/state/notifier.json`) is older than `DRILL_MAX_AGE_DAYS` (default 35), it drills every
host in a background thread, sends one ntfy (low on success, high on failure), and
retries daily after a failure (`DRILL_RETRY_HOURS`).

## CLI usage

Options go **before** the subcommand, except `--keep-workdir`:

```text
ubverify.py [options] verify
ubverify.py [options] drill [--keep-workdir]
ubverify.py [options] print-config
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--client NAME` | all clients | only this client |
| `--manifest PATH` | `MANIFEST` | manifest file or directory |
| `--pick latest\|oldest` | `latest` | which backup to use (`verify`, `drill`) |
| `--min-age MIN` | `MIN_AGE_MIN` | minutes a backup must be untouched (`verify`, `drill`) |
| `--[no-]required-from-server` | `REQUIRED_FROM_SERVER` | take `required` from the server (`verify`, `print-config`) |

For example, inside the running container:

```bash
docker exec -ti ubverify python3 ubverify.py --client my-client verify
```

- Without `--client`, every client directory under `BACKUP_ROOT` is processed. Hidden
  directories, symlinks, and UrBackup's server-internal directories (`urbackup`,
  `urbackup_tmp_files`, `clients`) are excluded; the `IGNORE_CLIENT_DIRS` env var adds
  further names to that exclusion list.
- `--client` names the client directory under `/backups` exactly and bypasses discovery.
- `verify` and `drill` write one JUnit XML report per client to `/reports`
  (`verify-<client>.xml`, `drill-<client>.xml`), with one test case per check, grouped
  as `ubverify.<client>.<group>` or `ubverify.drill.<client>.<group>`. This is what a CI
  job can consume.
- `verify` and `drill` send their own ntfy (low on success, high on failure) when run by
  hand; the daemon silences them and sends its own. To suppress
  notifications for one run, use `docker exec -e NTFY_TOPIC= ...`.
- `print-config` prints the resolved, merged manifest for each client (including the
  derived `required` list when `--required-from-server` is given) and validates it. It
  is the fastest way to see what the verifier will do.

Exit status: `0` passed, `1` check failures, `2` manifest or configuration error.

## Configuration reference

### Compose services

`urbackup`: the server, from `uroni/urbackup-server-docker`.

`ubverify`: the verification daemon. The docker image needs these mounts for full functionality:

| Container path | Source | Mode | Purpose |
| --- | --- | --- | --- |
| `/backups` | your UrBackup backup storage | `ro` | verify and drill both read the tree directly, and calculate disk usage |
| `/var/run/docker.sock` | host socket | `rw` | create throwaway DB drill containers |
| `/opt/ubverify/manifest.json` (or `/opt/ubverify/hosts`) | `./manifest.json` (or `./hosts`) | `ro` | manifest file or folder |
| `/state` | volume `ubverify-state` | `rw` | tracking state in `notifier.json` |
| `/reports` | `./reports` | `rw` | JUnit XML |
| `/restore-drill` | tmpfs (or bind mount with room) | `rw` | scratch space for the restore drill |

### Environment variables

Set in the docker compose file. Alternatively, can be moved to a separate env file and
passed via `env_file:`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BACKUP_ROOT` | `/backups` | root of the backup tree: `<root>/<client>/<YYMMDD-HHMM>/` |
| `MANIFEST` | `/opt/ubverify/manifest.json` | manifest file or directory; `--manifest` overrides |
| `URBACKUP_API` | `http://127.0.0.1:55414/x` | UrBackup API base URL; the compose file uses `host.docker.internal` because the server is on host networking |
| `URBACKUP_USER` / `URBACKUP_PASS` | `admin` / *(unset)* | API credentials; anonymous login is tried first, an admin account is the reliable path |
| `REQUIRED_FROM_SERVER` | 0 | change to `1` to derive `required` from each client's server-side default directories; see [above](#required-list-from-server-settings) |
| `NTFY_URL` | `https://ntfy.sh` | ntfy server base URL |
| `NTFY_TOPIC` | *(unset)* | ntfy topic; leave unset to disable notifications |
| `NTFY_TOKEN` | *(unset)* | bearer token for protected topics |
| `MIN_AGE_MIN` | 10 | time (in minutes) backup directory must be untouched before it counts as settled |
| `POLL_SECONDS` | 300 | API poll interval (in seconds) |
| `STALE_DAYS` | 3 | age (in days) after which a client with no new backup alerts |
| `DRILL_ENABLE` | 0 | `1` runs monthly drills from the daemon; the sample compose file turns this on |
| `DRILL_MAX_AGE_DAYS` | 35 | maximum age (in days) of the last drill before it is considered overdue |
| `DRILL_RETRY_HOURS` | 24 | minimum time between drill attempts after a failed drill |
| `SCAN_LIMIT_MB` | 64 | how much of a text dump (decompressed) the `CREATE TABLE` probes scan; `0` for unlimited |
| `IGNORE_CLIENT_DIRS` | *(unset)* | comma-separated extra directory names under `BACKUP_ROOT` to treat as server-internal rather than clients |
| `TZ` | UTC | time zone of the logs and of UrBackup's directory names; use the same one as the server |
| `DUMP_TS_PATTERN` | ISO 8601 format | regex with named groups `prefix` and `ts` for parsing database backup filenames. Default matches `date -u -Iseconds`. Validated at startup; the `ts` group must sort lexicographically. |

Some variables do not need to be customized since they are internal or defined by UrBackup,
but are exposed anyway:

| Variable | Default | Meaning |
| --- | --- | --- |
| `FREE_SPACE_PATH` | `BACKUP_ROOT` | The path to check for disk usage reports |
| `BACKUP_TS_PATTERN` | `^\d{6}-\d{4}$` | timestamp format for UrBackup client folders |

## Scheduling

The container schedules itself; nothing external is required.

- **Fast loop:** `ubnotify` polls UrBackup's API. When a host's file or image backup
  timestamp advances and the backup is clean, it runs `verify` for that host and sends the
  low-priority notice with the verdict; on failure it raises a high-priority alert instead.
- **Stale checks:** each poll cycle also checks for clients past `STALE_DAYS` and for an
  overdue drill.
- **Slow loop:** with `DRILL_ENABLE=1`, the monthly drill runs in a background thread so
  polling continues while Postgres and MariaDB containers start up. A failed drill retries
  daily; a successful one updates `notifier.json` and one ntfy is sent per drill run.

## Trust boundaries and limitations

- The backup tree is treated as **data, not instructions**. The verifier only parses it.
  Config files are fed to `json`/`tomllib`/`configparser`/`yaml`/`crossplane` and never
  executed. `sqlite` dump text is loaded with `executescript` into a scratch database.
  SQLite SQL cannot call out of the file, but it can create large tables, so the drill
  volume should have headroom.
- The dump globs are the verifier's weakest point on a new host: a pattern that matches
  nothing is a failure, but a pattern that matches *the wrong file* fails the format
  check for that file (which is loud, not silent).
- **The Docker socket gives `ubverify` root-equivalent access to the host**, including
  write access to the backups, and mounting it `ro` does not change that. It is only used
  for Postgres and MariaDB drills; if you do not run those, remove the mount.
- `ubverify` itself writes only to `/state`, `/reports` and `/restore-drill`. It does
  not touch the backup tree, which is mounted read-only.
- The ntfy token and UrBackup password sit in `docker-compose.yml`, or the file you pass
  with `env_file:`; keep it `chmod 600` and out of version control. Prefer a topic on
  your own ntfy server or a token-protected one for anything with hostnames.
- Verification does not prove *application-level* correctness. A dump with tables and
  rows restores, but only your own application checks prove the data is the right data.
  Add a host-specific shell check or a CI job if you need that.
- `--required-from-server` trusts the server's view of a client's configuration. When
  directories are configured on the client itself, the server cannot see them and the
  manifest's `required` is used instead. This is logged, not silent.

## Troubleshooting

- The container does not start: `not a directory`, or a mount error for `manifest.json`
  - Docker creates a directory when the source of a volume does not exist, so
    `/opt/ubverify/manifest.json` may have become one. Delete it, create the real file
    and start the container again.

- `required <pattern>: 0 file(s)` although the directory has files
  - The path is stored differently than you expect, or the pattern only matches
    directories: `dir/*` does not look into subdirectories, `dir/**/*` does. To see
    where files actually landed:

     ```bash
     docker exec -ti ubverify \
      sh -lc 'find /backups/<client> -maxdepth 4 | head -50'
     ```

- `required-from-server` produced unexpected patterns, or fell back to the manifest
  - Every derivation decision is logged with a `[required-from-server]` prefix,
    including entries stored without their parent (`/home/db-backups/` stored as
    `db-backups/**/*`) and entries that could not be located at all. Run
    `--required-from-server --client <name> print-config` to see the exact list. A
    fallback to the manifest means the API was unreachable or `default_dirs` was empty
    (client-managed settings). Check `URBACKUP_API` and credentials in the log.
  - A directory with a custom name in UrBackup (`/path|name`) is looked up by its path
    only and may not be found. Use the manifest's `required` for such clients.

- Verify fails with `dump is empty (0 bytes)`
  - The dump command failed on the client, but its script kept the empty file. The
    current [`urbackup_prefilebackup`](urbackup_prefilebackup.md) removes failed dumps;
    in your own script, do the same and use `set -o pipefail` if you compress dumps.

- Verify fails with `newest dump is ... older than the backup`
  - The last dumps failed and were removed, or the database is dumped less often than
    `dump_max_age_days`. Look for errors in the client's backup log in UrBackup.

- Edits to `manifest.json` have no effect
  - The manifest is read again for every verify and drill, so no restart is needed. A
    poll only verifies clients with a new backup; run `verify` by hand to check sooner.
  - Many editors, `sed -i` and `git pull` replace the file, while a container with a
    single-file mount keeps the old one. Compare with `print-config`, and run
    `docker restart ubverify` if it is outdated. Mounting the `hosts/` directory instead
    avoids this.
  - Changes to environment variables or mounts need `docker compose up -d`.

- Verify fails for the old dumps of a container you removed
  - Delete the dumps, or list the databases to check [by name](manifest.md#dumps-by-name)
    instead of with a glob; dumps that are not listed are ignored.

- Verify fails with `<kind> dumps present: no files matched`
  - The host has no such dumps, but inherits the globs from `defaults`. Set the kind to
    `[]` for that host.

- Verify fails with `end-of-dump marker missing`
  - The dump is incomplete, often because the disk was full or the dump was interrupted.
    For SQLite, `sqlite3` may be too old for the database; see [the script's
    notes](urbackup_prefilebackup.md#sqlite).

- A config fails with `MissingSectionHeaderError` or a YAML `ConstructorError`
  - The file has a known extension, but another format (such as a `.cfg` file that is
    not INI) or uses application-specific YAML tags. Use narrower `configs` patterns.

- Verify fails with `no CREATE TABLE in scan window` on a large dump
  - The probe reads the first `SCAN_LIMIT_MB` of decompressed content. Confirm with
    `grep -c 'CREATE TABLE' <dump>` whether the statement exists at all (a truncated dump)
    or merely past the window (`SCAN_LIMIT_MB=0` to scan everything).

- A phantom client like `urbackup` or `clients` shows up in `print-config` / verify output
  - Those are the server's own storage-internal directories: `urbackup` holds server
    metadata, `urbackup_tmp_files` is a staging area, and `clients` holds symlinks to
    each client's most recent backup. They are excluded automatically. If something else
    server-internal appears, add its name to `IGNORE_CLIENT_DIRS` (comma-separated).

- Manifest errors on startup
  - The log lists every problem at once, for example `hosts.host-b: must be an object`.
    See [type strictness](manifest.md#type-strictness). JSON `"[]"` is a string, not an
    empty list; write `[]` unquoted.

- `manifest not found`, or a host uses the wrong settings
  - The client key must match the directory name under `/backups` exactly.
    `print-config` without `--client` lists what the verifier sees.

- No notifications
  - `NTFY_TOPIC` unset disables them silently. On first start no notice is sent until
    the next completed backup by design. `docker compose logs ubverify` shows `ntfy
    publish failed` with the HTTP error.

- Drill fails with `docker CLI not found`
  - The image installs the docker CLI; the container also needs `/var/run/docker.sock`
    mounted. Check the mount and that the host's socket group allows access.

- Drill containers left behind
  - Names start with `ubverify-drill-pg-` / `ubverify-drill-my-`. The script removes
    them after each dump, but not if `ubverify` is stopped in the middle of a drill. Run
    `docker rm -f $(docker ps -aq --filter name=ubverify-drill)`.

## Development

The code needs Python 3.14 or newer.

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check . && mypy ubcommon.py ubnotify.py ubverify.py
shellcheck urbackup_prefilebackup
pytest                   # includes real restore drills in throwaway containers
pytest -m "not docker"   # quick run without docker
```

The tests also check that `hosts/` and `manifest.json.example` describe the same
manifest, that the examples in `manifest.md` are valid, and that every manifest key and
environment variable is documented.
