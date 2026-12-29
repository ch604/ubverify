# urbackup-verify

A sidecar for [uroni/urbackup-server-docker](https://github.com/uroni/urbackup-server-docker)
that watches your backups, notifies you through [ntfy](https://ntfy.sh), and proves the
backup artifacts are actually usable.

UrBackup tells you a backup job finished. It does not tell you whether the Postgres dump
inside it loads, whether a config file got truncated, or whether a restore would succeed.
This stack adds that:

- **Low-priority ntfy** when a file or image backup completes cleanly, with free space
  on the backup volume and the storage each host uses.
- **High-priority ntfy** when a backup reports failure, when content verification fails,
  when a client is stale, or when a scheduled restore drill fails.
- **Fast validation** after every completed backup: file presence, config and nginx
  syntax, dump format, completeness and age; no database engines involved.
- **Monthly restore drill**: restores flat files, configs and every dump into scratch
  locations (throwaway Postgres/MariaDB containers, in-process SQLite), queries the
  result, then cleans up.

The server container itself is unmodified; everything here is additional containers and
scripts.

The repo also has two optional extras:

- [`ub_multiline.js`](https://github.com/ch604/ubverify/wiki/Tampermonkey), a browser script
  that makes long path lists in the UrBackup web interface easier to edit;
- [`urbackup_prefilebackup`](https://github.com/ch604/ubverify/wiki/Urbackup-Prefile), a
  script for your **clients** that dumps gzipped Postgres, MariaDB and SQLite databases
  right before each backup, with file names that the verifier understands. If you use
  this script, then reference the recommended globs in the link in this bullet point for
  your manifest file.

## Contents

- [How it works](#how-it-works)
- [Quick start](#quick-start)
- Further reading on [The Wiki](https://github.com/ch604/ubverify/wiki)

## How it works

The `ubverify` image ships three files under `/opt/ubverify`:

- `ubcommon.py` is the shared library: environment configuration, manifest loading and validation,
  backup/dump discovery helpers, the result model, ntfy publishing, and the UrBackup API
  client.
- `ubnotify.py` polls the UrBackup API, sends notifications, and starts verification when
  a backup timestamp advances. It also runs the monthly drill in a background thread.
- `ubverify.py` is the one-shot worker (also usable by hand or from CI). It reads the backup
  tree on disk directly; UrBackup file backups are plain files and hardlinks, no database
  or engine needed for the fast loop.

## Quick start

You need Docker with the compose plugin on the UrBackup server, and at least one client
with a finished **file** backup.

1. **Download the compose file and the sample manifest:**

   ```bash
   mkdir -p /opt/ubverify && cd /opt/ubverify
   wget https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/docker-compose.yml
   wget -O manifest.json https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/manifest.json.example
   ```

2. **Edit `docker-compose.yml`:**

   - If UrBackup already runs elsewhere, remove the `urbackup` service, the `depends_on`
     of `ubverify`, and point `URBACKUP_API` to your server.
   - Replace every `/path/to/...`. Both services must use the same backup folder. Give
     `/restore-drill` room for the largest set of files and dumps of a single client.
   - Set `URBACKUP_USER` and `URBACKUP_PASS` to an UrBackup admin account.
   - Set `NTFY_TOPIC` to a unique name and subscribe to it in the ntfy app. Topics on
     `ntfy.sh` are public, so use a token or your own server for anything sensitive.
   - Set `TZ` to your time zone in both services.
   - The file contains passwords: `chmod 600 docker-compose.yml`.

3. **See what UrBackup wrote**, since the manifest has to match it:

   ```bash
   ls /path/to/your/backup/folder                  # one directory per client
   ls /path/to/your/backup/folder/<client>/        # one directory per backup
   ls /path/to/your/backup/folder/<client>/<YYMMDD-HHMM>/
   ```

   A directory may be stored under its full path (`home/db-backups/`) or only its last
   part (`db-backups/`), depending on what else the client backs up.

4. **Describe your hosts in `manifest.json`.** Rename the sample hosts to your client
   directory names, and delete what you do not need. A small manifest is a fine start:

   ```json
   {
     "hosts": {
       "my-client": {
         "required": ["etc/**/*", "db-backups/*"],
         "dumps": { "postgres": ["db-backups/*.psql.gz"] }
       }
     }
   }
   ```

   The [sample](manifest.json.example) covers three kinds of hosts:

   | Host | Shows |
   | --- | --- |
   | `host-a` | a Docker host that dumps its databases with [`urbackup_prefilebackup`](https://github.com/ch604/ubverify/wiki/Urbackup-Prefile) |
   | `host-b` | a web server with nginx configs, uploads and one MariaDB database |
   | `host-c` | plain files, without databases |

5. **Try it by hand** until the result is what you expect. This needs neither the API
   nor ntfy. Options go *before* the subcommand:

   ```bash
   alias ubtest='docker run --rm -v /path/to/your/backup/folder:/backups:ro \
     -v /opt/ubverify/manifest.json:/opt/ubverify/manifest.json:ro \
     ghcr.io/ch604/ubverify:latest python3 ubverify.py'
   ubtest --client my-client print-config   # the settings that apply to this client
   ubtest --client my-client verify         # check its latest backup
   ```

6. **Start the stack:**

   ```bash
   docker compose up -d
   docker compose logs -f ubverify
   ```

   The first poll only records the current backups. Notifications start with the next
   completed backup.

7. **Run one drill by hand** before trusting the schedule:

   ```bash
   docker exec -ti ubverify python3 ubverify.py --client my-client drill
   ```

   Add `--keep-workdir` after `drill` to look at the restored files afterwards.
