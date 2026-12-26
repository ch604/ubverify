# urbackup_prefilebackup Script

This is the script I use for urbackup to back up containerized psql/sql, and dump sqlite
dbs to a backup location. Provided in case it proves useful to someone.

## Usage

Place this file at the prefilebackup location for your install, typically
`/usr/local/etc/urbackup/prefilebackup`. Add details to the variables at the top of the
file as needed for your server, and make it executable:

```bash
chmod 700 /usr/local/etc/urbackup/prefilebackup
```

The client needs `docker`, also for SQLite. Include the dump directory
(`BACKUP_LOCATION`, by default `/home/db-backups`) in the directories UrBackup backs up.

| Array name | Usage | Purpose |
| --- | --- | --- |
| PGSQL_CONTAINERS | Postgresql docker container names | Enumerates the individual containers to be backed up. All databases are dumped. |
| PGSQL_ARGS | Named array element matching a container name with a string of CLI args | Provide pg_dumpall arguments for a given container. |
| MARIADB_CONTAINERS | Mariadb docker container names | Enumerates the individual containers to be backed up. All databases are dumped. |
| MARIADB_ARGS | Named array element matching a container name with a string of CLI args | Provide mariadb-dump arguments for a given container. |
| SQLITE_PATHS | Full paths of sqlite files | List of individual sqlite databases to dump. |

## What it writes

One file per container or database and run, named `<name>.<UTC time>.<extension>.gz`:

| Kind | Example | Manifest pattern |
| --- | --- | --- |
| Postgres | `docmost-db.2026-12-22T01:00:00+00:00.psql.gz` | `"postgres": ["db-backups/*.psql.gz"]` |
| MariaDB | `wiki-db.2026-12-22T01:00:00+00:00.sql.gz` | `"mariadb": ["db-backups/*.sql.gz"]` |
| SQLite | `_opt_app_data_db.2026-12-22T01:00:00+00:00.sqlite.gz` | `"sqlite": ["db-backups/*.sqlite.gz"]` |

Depending on what else the client backs up, the directory may be stored as
`home/db-backups/` instead; adjust the patterns to match.

To check only certain databases (e.g. to ignore dumps for containers no longer in use),
use `<name>` from the file name to list them [by name](manifest.md#dumps-by-name)
instead of with a pattern.

The newest `RETENTION` dumps (default 5) of each name are kept. A failed dump is logged
and removed without failing the backup, and does not rotate out older ones. The verifier
then reports the database once its newest dump is older than `dump_max_age_days`.

### SQLite

SQLite dumps run in a container (`SQLITE_IMAGE`), because the `sqlite3` of many
distributions is too old for the schema of newer applications. Old versions even exit
successfully after writing an incomplete dump. The container mounts the directory of the
database, not just the file, since recent writes can be in a `-wal` file next to it. Pin
`SQLITE_IMAGE` to a specific tag if you want the same version on every client.

## Example setup

```code
PGSQL_CONTAINERS=(
  "affine-db"
  "docmost-db"
  "immich-db"
)

declare -A PGSQL_ARGS
# not every container may need additional arguments; add named array elements as needed.
PGSQL_ARGS["immich-db"]="-U immich"

# no mariadb containers? no problem. leave it blank.
MARIADB_CONTAINERS=()
declare -A MARIADB_ARGS

SQLITE_PATHS=(
  "/opt/photoprism/storage/index.db"
  "/home/urbackup/backup_server.db"
)
```
