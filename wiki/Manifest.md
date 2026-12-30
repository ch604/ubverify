# `manifest.json` reference

`ubverify.py` reads this manifest to know what a good backup looks like for each
UrBackup
client. It is a plain JSON file with **strict validation**: unknown keys, wrong types,
non-array list fields and non-relative glob patterns are all rejected with a message,
and the run stops with exit status `2`. Nothing is coerced or rewritten; if the manifest
is wrong, the verifier says so instead of guessing.

Where it lives, in order of precedence:

1. `--manifest PATH` on the command line
2. the `MANIFEST` environment variable (`/opt/ubverify/manifest.json` in the compose
file)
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
| `max_age_days` | number > 0 | unset | files | Warns when the newest file matched by `flat_files` is older than this. |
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
| `dumps.path`, `dumps.<name>` | string, object | unset | dumps | Databases to check by name (see [below](#dumps-by-name)). |

### Disabling a check

An empty array, `[]`, disables that check; the verifier logs `[files] flat_files not
configured or empty; skipping` and adds no result for it. An absent key behaves the
same, except that a missing `required` list logs a warning.

Because `dumps` and `images` are objects, overrides merge per kind: a host that sets
`"dumps": { "mariadb": [] }` disables only MariaDB dumps and keeps the inherited
Postgres and SQLite globs. To disable all dumps, each sub-string must be given an empty
array: `"dumps": { "postgres": [], "mariadb": [], "sqlite": [] }`

`required` is a presence gate, and the other groups are content checks. If you disable
`flat_files` because a host has none, also remove any `required` pattern that pointed at
the same directories.

### Choosing patterns

Start narrow. Every file matched by a content check has to pass it:

- `flat_files` fails on any 0-byte file, and software directories are full of those.
  Point it at data such as uploads or documents, and use `required` for the rest.
- `configs` parses every file with a known extension. A broad `etc/**/*` will find
  `.cfg` files that are not INI, or YAML files with application-specific tags.

### What each dump check accepts

- **Postgres:** custom format (`PGDMP` magic): `pg_restore --list` must succeed and list
  at least one `TABLE`, and `pg_restore` must be able to read the file to its end.
  Anything else is treated as plain SQL and must contain `CREATE TABLE` in its first
  64 MiB (see `SCAN_LIMIT_MB`) and end with the `dump complete` trailer.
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

### Dumps by glob

List the matching patten for all databases in a given folder or folders:

```json
"dumps": {
  "postgres": ["db-backups/*.psql"],
  "mariadb": ["db-backups/*.sql", "more-db-backups/*.sql.gz"],
  "sqlite": ["db-backups/*.sqlite"]
}
```

### Dumps by name

List databases by name to choose exactly which ones are checked and drilled, and with
which image:

```json
"dumps": {
  "path": "db-backups",
  "docmost-db": {
    "type": "postgres"
  },
  "immich-db": {
    "type": "postgres",
    "test_image": "ghcr.io/immich-app/postgres:19-vectorchord1.5.0"
  },
  "wiki-db": {
    "type": "mariadb"
  },
  "sonarr": {
    "type": "sqlite",
    "prefix": "_opt_sonarr_config_sonarr_db"
  }
}
```

| Key | Required | Meaning |
| --- | --- | --- |
| `path` | no | Directory inside the backup that holds the dumps, without wildcards. Default: the backup root. Can be set once in `defaults`. |
| `<name>.type` | yes | `postgres`, `mariadb` or `sqlite`. |
| `<name>.test_image` | no | Image for the restore drill of this database. Default: `images.<type>`. Not allowed for `sqlite`. |
| `<name>.prefix` | no | Start of the dump's file name, when it differs from the name. |

- The name (or `prefix`) must be the whole file name up to the timestamp: `immich-db`
  finds
  `immich-db.<timestamp>.psql`, but not `immich-db-old.<timestamp>.psql`. With
  [`urbackup_prefilebackup`](Urbackup-Prefile) that is the container name, or for
  SQLite the path with `/` and `.` replaced by `_`.
- Every listed database must have a dump; a missing one **fails** and the message shows
  the names that were found.
- Files of databases that are not listed are ignored, such as old dumps of a removed
  container. A new database is therefore not checked until you add it.
- `null` drops a database inherited from `defaults`: `"wiki-db": null`.
- For `test_image`, use the major version the database runs on, or a newer one. A dump
  from a newer version may not restore into an older one.

**Names and globs can be combined.** The globs then cover only the files that do not
belong
to a named database, so you can list just the databases that need their own image. Old
dumps matched by a glob are still checked, and fail once they are older than
`dump_max_age_days`:

```json
"dumps": {
  "postgres": ["pgdumps/**/*.psql"],
  "mariadb": [],
  "path": "db-backups",
  "immich-db": {
    "type": "postgres",
    "test_image": "ghcr.io/immich-app/postgres:19-vectorchord1.5.0"
  },
  "wiki": {
    "type": "mariadb",
    "prefix": "wiki-db"
  },
  "sonarr": {
    "type": "sqlite",
    "prefix": "_opt_sonarr_config_sonarr_db"
  }
}
```

### nginx configs

nginx files have their own key because `.conf` is used by many other programs, and site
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
/backups/<client>/<YYMMDD-HHMM>/
```

Rules, all enforced: the verifier rejects patterns that break them.

- **Relative only.** No leading `/`. UrBackup may store `/opt/app` as `opt/app` or, if
  its parent is not backed up, as `app`. Look at a backup to see which one applies.
- **Forward slashes only.** Backslashes are rejected.
- **No `..`** segments.
- **`*` does not cross `/`.** It matches files within one directory.
- **`**` crosses directories.** Use `dir/**/*` for "every file at any depth under
  `dir`". A pattern ending in `/**` (or a bare `**`) is rejected, because what it
  matches depends on the Python version.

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
| `"[]"` | **rejected**: a string, not an array |
| `"opt/**/*"` | **rejected**: a string, not an array |
| `null` | same as an absent key; **rejected** inside `dumps` |
| `[123]` | **rejected**: not an array of strings |

Also rejected: unknown keys in a section, unknown top-level keys (only `defaults` and
`hosts`), unknown dump kinds (only `postgres`, `mariadb`, `sqlite`), unknown image keys
(only `postgres`, `mariadb`), a named database without a valid `type`, a non-object
`defaults`/`hosts`/`dumps`/`images`, an empty or whitespace-padded pattern, and a
non-positive or non-numeric `max_age_days` or `dump_max_age_days`.

Problems in the file structure and in `defaults` are reported together at startup:

```text
[2026-12-22 15:47:07] manifest error:
[2026-12-22 15:47:07] errors in /opt/ubverify/manifest.json:
defaults.max_age_days: must be a positive number
hosts.host-b: must be an object
```

A host section is checked when that client's turn comes, after merging it with
`defaults`. Run `print-config` without `--client` to check all of them:

```text
[2026-12-22 15:47:07] manifest error:
[2026-12-22 15:47:07] errors for client 'host-b':
flat_files: must be a JSON array of strings, e.g. ["opt/**/*"]; use [] to disable
dumps.wiki-db: type: must be one of ['mariadb', 'postgres', 'sqlite']
```

Exit status: `0` all checks passed, `1` one or more checks failed, `2` manifest invalid
or unreadable.

## How overrides merge

The effective config for a client is `defaults` deep-merged with the client's section
(or `<client>.json`):

- **Objects merge key by key** (`dumps`, `images`): a host can override one dump kind,
  named database or image without repeating the rest.
- **Arrays and scalars replace wholesale**: `flat_files` in a host section replaces the
  inherited `flat_files` entirely, so restate any default patterns you still want. Use
  `[]` to drop them.

## Restore drill

`ubverify.py drill` uses the same keys:

- `flat_files`, `configs` and `nginx_configs` are copied to a scratch directory and
  checksummed against the backup, then the copied config files are parsed again.
- Each Postgres and MariaDB dump is restored into a throwaway container from the
  `test_image` of its database, or else from `images.postgres` / `images.mariadb`;
  the table count must be above zero.
- SQLite dumps are imported/opened in-process and queried.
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

[`manifest.json.example`](https://github.com/ch604/ubverify/blob/main/manifest.json.example)
is a complete single-file manifest, and
[`hosts/`](https://github.com/ch604/ubverify/tree/main/hosts) is the same manifest as a
directory. To use the directory, set
`MANIFEST=/opt/ubverify/hosts` and mount it at that path; both are prepared as comments
in
[`docker-compose.yml`](https://github.com/ch604/ubverify/blob/main/docker-compose.yml).
