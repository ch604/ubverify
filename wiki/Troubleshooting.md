# Troubleshooting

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
    current [`urbackup_prefilebackup`](Urbackup-Prefile) removes failed dumps;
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
  - Delete the dumps, or list the databases to check [by name](Manifest#dumps-by-name)
    instead of with a glob; dumps that are not listed are ignored.

- Verify fails with `<kind> dumps present: no files matched`
  - The host has no such dumps, but inherits the globs from `defaults`. Set the kind to
    `[]` for that host.

- Verify fails with `end-of-dump marker missing`
  - The dump is incomplete, often because the disk was full or the dump was interrupted.
    For SQLite, `sqlite3` may be too old for the database; see [the script's
    notes](Urbackup-Prefile#sqlite).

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
    See [type strictness](Manifest#type-strictness). JSON `"[]"` is a string, not an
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
