# urbackup_prefilebackup Script

This is the script I use for urbackup to back up containerized psql/sql, and dump sqlite dbs to a backup location. Provided in case it proves useful
to someone.

## Usage

Place this file at the prefilebackup location for your install, typically `/usr/local/etc/urbackup/prefilebackup`. Add details to the variables at the
top of the file as needed for your server.

| Array name | Usage | Purpose |
| --- | --- | --- |
| PGSQL_CONTAINERS | Postgresql docker container names | Enumerates the individual containers to be backed up. All databases are dumped. |
| PGSQL_ARGS | Named array element matching a container name with a string of CLI args | Provide pg_dumpall arguments for a given container. |
| MARIADB_CONTAINERS | Mariadb docker container names | Enumerates the individual containers to be backed up. All databases are dumped. |
| MARIADB_ARGS | Named array element matching a container name with a string of CLI args | Provide mariadb-dump arguments for a given container. |
| SQLITE_PATHS | Sqlite file names | List of individual sqlite databases to dump. |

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
