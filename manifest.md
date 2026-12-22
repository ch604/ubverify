# `manifest.json` reference

`ubverify.py` reads this manifest to know what a good backup looks like for each UrBackup
client. It is a plain JSON file with **strict validation**: unknown keys, wrong types,
non-array list fields and non-relative glob patterns are all rejected with a message,
and the run stops with exit status `2`. Nothing is coerced or rewritten; if the manifest
is wrong, the verifier says so instead of guessing.

Where it lives, in order of precedence:

1. `--manifest PATH` on the command line
2. the `MANIFEST` environment variable (`/opt/ubverify/manifest.json` in the compose file)
3. `/opt/ubverify/manifest.json` (default)

## Two layouts

`--manifest` accepts either a single JSON file or a directory.

### Single file

```json
{
  "defaults": { "required": ["config/**/*"], "flat_files": ["files/**/*"] },
  "hosts": {
    "host-a":  { "configs": ["config/**/*", "etc/**/*"] },
    "host-b":  { "flat_files": [] }
  }
}
```

- `defaults` (optional) is applied to every client.
- `hosts` (optional) maps a client name to overrides. The key must be exactly the client
  directory name under `/backups` (the UrBackup client name).
- A client not listed under `hosts` uses `defaults` unchanged.

### Directory of per-host files

`--manifest /opt/ubverify/hosts`:

```code
hosts/
├── defaults.json          # optional; applied to every client
├── host-a.json            # overrides for host-a
└── host-b.json            # overrides for host-b
```

Each `<client>.json` is validated with the same rules as a host section of the
single-file layout; `hosts` is not a valid key inside it. The file name must match the
client directory name exactly, including case.

## Section keys

Every key in a section (whether under `defaults`, `hosts.<client>`, or a per-host file)
is one of the following. All of them are optional. The group helps identify related log
lines.

| Key | Type | Default | Group | What the verifier does with it |
| --- | --- | --- | --- | --- |
| `max_age_days` | number > 0 | unset | none | Warns when the newest file matched by `flat_files` is older than this. |
| `dump_max_age_days` | number > 0 | 2 | dumps | Fails when the newest dump of a database is more than this much older than the backup. |
| `required` | array of globs | `[]` | structure | For each pattern: at least one matching **file** must exist. |
| `flat_files` | array of globs | `[]` | files | At least one matching file must exist, none may be 0 bytes; reports file count and total size. |
| `configs` | array of globs | `[]` | configs | Matching files must exist and be non-empty; `.json`, `.toml`, `.ini`, `.cfg`, `.yaml`, `.yml`, `.xml` must parse. |
| `nginx_configs` | array of globs | `[]` | configs | Matching files must exist, be non-empty and have valid nginx syntax, whatever their extension (see below). |
| `dumps.postgres` | array of globs | `[]` | dumps | Each matching file must be a Postgres dump (see below). |
| `dumps.mariadb` | array of globs | `[]` | dumps | Each matching file must be a MariaDB/MySQL dump. |
| `dumps.sqlite` | array of globs | `[]` | dumps | Each matching file must be a SQLite database (or SQL dump). |
| `images.postgres` | string | `"postgres:17"` | none | Container image used by the restore drill for Postgres dumps. |
| `images.mariadb` | string | `"mariadb:11"` | none | Container image used by the restore drill for MariaDB dumps. |

### Disabling a check

An empty array, `[]`, disables that check/group; the verifier logs `[files] flat_files
not configured; skipping` and adds no result for it. An absent key behaves the same.

Because `dumps` and `images` are objects, overrides merge per kind: a host that sets
`"dumps": { "mariadb": [] }` disables only MariaDB dumps and keeps the inherited
Postgres and SQLite globs. To disable all dumps, each sub-string must be given an empty
array: `"dumps": { "postgres": [], "mariadb": [], "sqlite": [] }`

`required` is a presence gate, and the other groups are content checks. If you disable
`flat_files` because a host has none, also remove any `required` pattern that pointed at
the same directories.

### What each dump check accepts

- **Postgres:** custom format (`PGDMP` magic): `pg_restore --list` must succeed and list
  at least one `TABLE`, and `pg_restore` must be able to read the file to its end.
  Anything else is treated as plain SQL and must contain `CREATE TABLE` in its first
  64 MiB and end with the `dump complete` trailer.
- **MariaDB:** a text dump whose header contains `MariaDB dump` or `MySQL dump`,
  containing `CREATE TABLE`, and ending with the `Dump completed` trailer.
- **SQLite:** a binary database (magic `SQLite format 3`) must pass
  `PRAGMA integrity_check` and contain at least one table. Anything else is treated as a
  `.dump` text, which must contain `CREATE TABLE` and end with `COMMIT;`.

A configured dump glob that matches no file **fails** too. If the `defaults` list a dump
kind that a host does not have, set it to `[]` for that host.

A file matched by a dump glob that does not meet its check **fails**, so keep each glob
limited to files of that kind. Files ending in `.gz` are decompressed transparently for
every check and for the drill.

### nginx configs

nginx files have their own key because `.conf` is used by many other programs and site
files often have no extension at all:

```json
"nginx_configs": [
  "etc/nginx/nginx.conf",
  "etc/nginx/conf.d/*.conf",
  "etc/nginx/sites-available/*"
]
```

- Each file is parsed on its own, so site files and snippets are fine. Includes are not
  followed; list every file you want checked.
- Every matched file must be nginx syntax. Avoid `etc/nginx/**/*`, which also matches
  certificates, `.htpasswd` files and the like.
- Use `sites-available`, not `sites-enabled`. The latter usually holds symlinks to
  absolute paths, which do not resolve inside the backup.
- Only syntax is checked. A missing certificate, a misspelled directive or a wrong
  argument is not detected; that needs `nginx -t` on the host. A missing `;` is only
  caught when the text after it no longer parses.

## Glob rules

Patterns are matched with Python's `pathlib.Path.glob` against the backup directory of
the host:

```shell
/backups/<client>/<YYMMDD-HHMMSS>/
```

Rules, all enforced: the verifier rejects patterns that break them.

- **Relative only.** No leading `/`. UrBackup stores a client's absolute paths without
  the leading slash: a backup of `/opt/app` lands at `opt/app`, so the pattern is
  `opt/app/**/*`.
- **Forward slashes only.** Backslashes are rejected.
- **No `..`** segments.
- **`*` does not cross `/`.** It matches files within one directory.
- **`**` crosses directories but yields directories only, never files.** A pattern
  ending in `/**` (or a bare `**`) matches nothing file-wise and is rejected with a
  message telling you to use `/**/*`. Use `dir/**/*` to mean "every file at any depth
  under `dir`".

Examples:

| Intent | Pattern |
| --- | --- |
| All files under `opt/app`, any depth | `opt/app/**/*` |
| All `.conf` files directly in `etc` | `etc/*.conf` |
| All `.conf` files at any depth | `**/*.conf` |
| Postgres dumps in `home/db-backups` | `home/db-backups/*.psql` |
| Dumps anywhere under `dumps/postgres` | `dumps/postgres/**/*` |
| SQLite files directly in `dumps/sqlite` | `dumps/sqlite/*.sqlite3` |

## Type strictness

List fields (`required`, `flat_files`, `configs`, `nginx_configs`, `dumps.*`) must be
real JSON arrays of strings:

| Written as | Result |
| --- | --- |
| `["opt/**/*"]` | accepted |
| `[]` | accepted; check disabled |
| `"[]"` | **rejected**: must be a JSON array, got str |
| `"opt/**/*"` | **rejected**: must be a JSON array, got str |
| `null` | **rejected**: must be a JSON array, got NoneType |
| `[123]` | **rejected**: pattern must be a non-empty string |

Also rejected: unknown keys in a section, unknown top-level keys (only `defaults` and
`hosts`), unknown dump kinds (only `postgres`, `mariadb`, `sqlite`), unknown image keys
(only `postgres`, `mariadb`), a non-object `defaults`/`hosts`/`dumps`/`images`, an empty
or whitespace-padded pattern, and a non-positive or non-numeric
`max_age_days` or `dump_max_age_days`.

All errors in a file are collected and printed at once:

```shell
[2026-12-21 15:47:07] manifest error: hosts.host-b.flat_files: must be a JSON array of
glob strings, got str; use [] to disable
[2026-12-21 15:47:07] manifest error: hosts.host-b.dumps.mysql: unknown dump kind
(supported: postgres, mariadb, sqlite)
```

Exit status: `0` all checks passed, `1` one or more checks failed, `2` manifest invalid
or unreadable.

## How overrides merge

The effective config for a client is `defaults` deep-merged with the client's section
(or `<client>.json`):

- **Objects merge key by key** (`dumps`, `images`): a host can override one dump kind or
  one image without repeating the rest.
- **Arrays and scalars replace wholesale**: `flat_files` in a host section replaces the
  inherited `flat_files` entirely, so restate any default patterns you still want. Use
  `[]` to drop them.

## Restore drill

`ubverify.py drill` uses the same keys:

- `flat_files`, `configs` and `nginx_configs` are copied to a scratch directory and
  checksummed against the backup, then the copied config files are parsed again.
- Each file matched by `dumps.postgres` / `dumps.mariadb` is restored into a throwaway
  container from `images.postgres` / `images.mariadb`; the table count must be above zero.
- Files matched by `dumps.sqlite` are imported/opened in-process and queried.
- Disabled kinds (`[]` or absent) are skipped.

## Checking your manifest

```bash
# What the verifier actually resolved for one client (defaults + overrides)
docker exec -ti ubverify python3 /opt/ubverify/ubverify.py --client host-a print-config

# Validate and run the content checks against the latest backup
docker exec -ti ubverify python3 /opt/ubverify/ubverify.py --client host-a verify

# See the exact files on disk if a pattern still matches nothing
docker exec -ti ubverify sh -lc 'find /backups/host-a -maxdepth 4 | head -50'
```

## Complete example

`/srv/urbackup/manifest.json`:

```json
{
  "defaults": {
    "max_age_days": 8,
    "required": ["opt/**/*", "home/db-backups/*"],
    "flat_files": ["opt/**/*"],
    "configs": ["etc/**/*.conf", "etc/**/*.json"],
    "dumps": {
      "postgres": ["home/db-backups/*.psql"],
      "mariadb": ["home/db-backups/*.sql"],
      "sqlite": ["home/db-backups/*.sqlite3"]
    },
    "images": {
      "postgres": "postgres:17",
      "mariadb": "mariadb:11"
    }
  },
  "hosts": {
    "home.computer": {
      "flat_files": ["username/**/*"],
      "required": ["username/**/*"],
      "configs": ["username/config/**/*"],
      "dumps": {
        "postgres": ["username/dumps/pgsql/*.psql"],
        "mariadb": [],
        "sqlite": ["username/dumps/sqlite/*.sqlite3"]
      }
    },
    "host-b": {
      "required": ["srv/app/**/*"],
      "flat_files": ["srv/app/**/*"],
      "configs": ["srv/app/*.yaml"],
      "dumps": { "mariadb": [], "sqlite": [] }
    }
  }
}
```

The equivalent directory layout:

```shell
hosts/defaults.json
hosts/home.computer.json
hosts/host-b.json
```

with `MANIFEST=/opt/ubverify/hosts` and the directory mounted at that path.
