# Restore drill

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
   [`test_image`](Manifest#dumps-by-name).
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
