# Trust boundaries and limitations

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
