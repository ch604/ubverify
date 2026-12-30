# Configuration reference

## Compose services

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

## Environment variables

Set in the docker compose file. Alternatively, can be moved to a separate env file and
passed via `env_file:`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `BACKUP_ROOT` | `/backups` | root of the backup tree: `<root>/<client>/<YYMMDD-HHMM>/` |
| `MANIFEST` | `/opt/ubverify/manifest.json` | manifest file or directory; `--manifest` overrides |
| `URBACKUP_API` | `http://127.0.0.1:55414/x` | UrBackup API base URL; the compose file uses `host.docker.internal` because the server is on host networking |
| `URBACKUP_USER` / `URBACKUP_PASS` | `admin` / *(unset)* | API credentials; anonymous login is tried first, an admin account is the reliable path |
| `REQUIRED_FROM_SERVER` | 0 | change to `1` to derive `required` from each client's server-side default directories; see [Required list from server settings](Required-From-Server) |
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
