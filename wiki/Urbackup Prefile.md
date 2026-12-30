# urbackup_prefilebackup Script

This is the script I use for urbackup to back up containerized psql/sql, and dump sqlite
dbs to a backup location, and to write a [restore inventory](#restore-inventory) of the
machine. Provided in case it proves useful to someone.

## Usage

Place this file at the prefilebackup location for your install, typically
`/usr/local/etc/urbackup/prefilebackup`. Add details to the variables at the top of the
file as needed for your server, and make it executable:

```bash
chmod 700 /usr/local/etc/urbackup/prefilebackup
```

The client needs `docker` for the database dumps, and `python3` for the inventory.
Include the dump directory (`BACKUP_LOCATION`, by default `/home/db-backups`) and the
inventory directory (`INVENTORY_LOCATION`, by default `/home/restore-inventory`) in the
directories UrBackup backs up, as well as supporting firewall files; `/etc/csf`,
`/etc/firewalld`, `/etc/ufw`, `/usr/local/csf/bin` if there are any csfpost hooks stored
there, etc.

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
use `<name>` from the file name to list them [by name](Manifest#dumps-by-name)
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

## Restore inventory

After the dumps, the script records what a file backup cannot show: what was installed,
which accounts existed and which services were enabled. The
[restore runbook](Restores) uses these files to rebuild the machine.

| Variable | Default | Purpose |
| --- | --- | --- |
| INVENTORY_LOCATION | `/home/restore-inventory` | Where to write. Set to `""` to write no inventory. |
| INVENTORY_TEMPLATE | `/usr/local/etc/urbackup/restore.template.json` | Hand-written part of `restore.json`. Optional. |
| SERVICE_ACCOUNTS | `()` | Account names below uid 1000 to record, such as a container's `PUID` user. |

Include `INVENTORY_LOCATION` in the directories UrBackup backs up.

| File | Content |
| --- | --- |
| `restore.json` | hostname, distro, architecture, hardware, disks, boot mode, network, plus your template |
| `packages.txt` | packages installed on request, from `apt`, `dnf` or `yum` |
| `users.json` | accounts with uid 1000 and up, `SERVICE_ACCOUNTS`, and their groups |
| `docker.txt` | containers with their compose project and directory, images and volumes |
| `systemd.txt` | enabled unit files |
| `network.txt` | addresses, routes, and nftables, ufw, firewalld and csf rules |
| `nonpkg.txt` | files in `/usr/local/bin` and `/opt/*/bin`, snap and flatpak lists |

The files are readable by root only and hold no password hashes. They do describe your
accounts, network and firewall, so protect the backups accordingly.

Each run removes the previous files first. A file that cannot be collected is left out
and logged, without failing the backup. So is a file with nothing to record, such as
`packages.txt` on a host without apt. `restore.json` is left out if the template is not
valid JSON.

### Portainer stacks

A stack deployed through Portainer has no compose file in the usual places. Its
directory in `docker.txt`, such as `/data/compose/3`, is a path inside the Portainer
container. The files are in Portainer's data volume, on the machine that runs the
**Portainer server**, also for stacks deployed to other machines through an agent.

Find the volume, usually `/var/lib/docker/volumes/portainer_data/_data`:

```bash
docker volume inspect portainer_data -f '{{.Mountpoint}}'
```

Back up the whole directory on that machine. In UrBackup, `|` gives it a readable name:

```text
/var/lib/docker/volumes/portainer_data/_data|portainer_data
```

| In the volume | Content |
| --- | --- |
| `compose/<stack id>/` | compose files and `stack.env` |
| `portainer.db` | stack definitions and names, environments, users, credentials |
| `certs/` and other files | Portainer's own keys and certificates |

Then check it in that machine's manifest entry, keeping the patterns it already has:

```json
"required": [
  "portainer_data/portainer.db",
  "portainer_data/compose/**/*"
],
"configs": ["portainer_data/compose/**/*.yml"]
```

`portainer.db` is a live database, so a file copy taken during a change may not be
usable. For a consistent copy, also use Portainer's own backup (**Settings** > **Back up
Portainer**) and store the archive in a directory UrBackup backs up. Both hold
credentials. Neither holds your application volumes.

### Firewalls

Whichever of nftables, ufw, firewalld and csf is installed is recorded. firewalld is
skipped when it is not running. For csf, `network.txt` also holds the port settings,
`csf.allow` and the `csfpre.sh` and `csfpost.sh` hooks, such as one that re-adds
Docker's rules.

This is a record to read, not a copy to restore from. Include the configuration in the
directories UrBackup backs up: `/etc/ufw`, `/etc/firewalld`, or `/etc/csf` with the
directory holding your hook scripts.

### The template

Write down what cannot be detected. A key set here replaces the detected value of the
same name, including the whole `network` object.

```json
{
  "install_source": "proxmox template 9000",
  "stacks": [
    { "name": "wiki", "path": "/opt/wiki", "depends_on": ["wiki-db"] }
  ],
  "ingress": { "nginx": true, "public": ["wiki.example.org"] },
  "acceptance": ["curl -fsS https://wiki.example.org returns 200"]
}
```

### Checking it in the manifest

Require the files this host should have, so a backup without them fails verification:

```json
"required": [
  "home/restore-inventory/restore.json",
  "home/restore-inventory/users.json",
  "home/restore-inventory/packages.txt"
]
```

Use `restore-inventory/...` if UrBackup stores the directory without `home/`. A
`required` list in a host section replaces the one in `defaults`, so restate any
patterns you still want.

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
