# How it works

The `ubverify` image ships three files under `/opt/ubverify`:

- `ubcommon.py` is the shared library: environment configuration, manifest loading and validation,
  backup/dump discovery helpers, the result model, ntfy publishing, and the UrBackup API
  client.
- `ubnotify.py` polls the UrBackup API, sends notifications, and starts verification when
  a backup timestamp advances. It also runs the monthly drill in a background thread.
- `ubverify.py` is the one-shot worker (also usable by hand or from CI). It reads the backup
  tree on disk directly; UrBackup file backups are plain files and hardlinks, no database
  or engine needed for the fast loop.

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
