# What the verify checks do

`ubverify.py verify` adds one result per check to the run and to the JUnit XML report. The
group element helps to identify related log lines.

| Group | Check | Passes when |
| --- | --- | --- |
| `structure` | `backup selected` | the chosen `<YYMMDD-HHMM>` directory exists |
| `structure` | `required <pattern>` | at least one **file** matches each `required` pattern (manifest, or derived from [server settings](Required-From-Server)) |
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
  failed on the client at backup time (see [Troubleshooting](Troubleshooting)).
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
  directive names and arguments are not checked. See [nginx configs](Manifest#nginx-configs).
- Checks that are disabled (`[]` or absent) are skipped with a log line and produce no
  result. Nothing is treated as "passed by default".

`--pick latest|oldest` selects which backup to inspect. `--min-age MIN` (default 10) skips
a backup whose directory was modified within the last `MIN` minutes so a still-running
backup is not verified mid-write; if none is old enough, the latest is used anyway. The
daemon passes `--min-age 0` once UrBackup reports a file backup as complete, so the new
backup is the one that gets checked.
