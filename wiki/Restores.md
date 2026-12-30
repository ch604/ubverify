# Machine restore runbook

Generic procedure for rebuilding any machine in the fleet from UrBackup file backups and
database dumps.

Two inputs are assumed:

1. **The backup snapshot** — `/backups/<client>/<YYMMDD-HHMM>/`, the tree `ubverify`
   already verifies and drills.
2. **A per-host restore inventory** — a small machine-readable export written into every
   backup. This is the list the backup itself cannot produce (what was installed, which
   accounts existed, which stacks are expected). See
   [Inventory](#per-host-restore-inventory).

## Principles

- **Rebuild the OS and packages, restore the data and configuration, re-create the
  databases from dumps, then start the applications.** Never restore a whole root
  filesystem on top of a fresh install.
- **One direction of dependency:** identity → storage → files → databases → containers →
  ingress → verification. Nothing starts before the layer it depends on is checked.
- **The backup is data, not truth about boot.** Files like `/etc/fstab`,
  `/etc/machine-id`, network configs, and udev rules describe old hardware or an old
  disk layout; they are read for reference, not copied back.
- **Secrets have a copy outside the backup server.** The backup server cannot be the
  only holder of the credentials needed to restore it. See the bootstrap kit.
- **Everything in the runbook is idempotent where possible** (create-if-missing,
  compare-before-overwrite) so a failed phase can be re-run.

## What the backup already gives you

The `ubverify` manifest is most of a restore plan already. Per host it lists:

- `dumps.path` plus named databases with `type` (postgres/mariadb/sqlite), `prefix`
  (sqlite filename stem), and `test_image` — enough to know which dump goes into which
  engine and which image it needs;
- `configs`, `nginx_configs`, `flat_files`, `required` — the paths that must exist and
  were checked.

What the manifest does **not** carry is the host-side context: distro, installed
packages, accounts, stack list, mount layout, ingress. That is the inventory.

## Per-host restore inventory

Written by the client's [`urbackup_prefilebackup`](Urbackup-Prefile#restore-inventory)
script into `/home/restore-inventory`. Include that directory in the UrBackup file
backup, so it lands in the snapshot as `home/restore-inventory/`, and add its files to
the manifest's `required` so `ubverify` fails if one is missing from a backup.

```code
/home/restore-inventory/
├── restore.json        # machine metadata + ordering + acceptance checks (detected values + your template)
├── packages.txt        # apt, dnf or yum packages installed on request
├── users.json          # accounts with uid>=1000 + SERVICE_ACCOUNTS, their groups, no hashes
├── docker.txt          # containers and their compose projects, images, volumes
├── systemd.txt         # systemctl list-unit-files --state=enabled
├── network.txt         # addresses, routes; nftables, ufw, firewalld and csf rules
└── nonpkg.txt          # files in /usr/local/bin and /opt/*/bin, snap and flatpak lists
```

Example `restore.json`:

```json
{
  "hostname": "host-b",
  "distro": "Ubuntu 24.04",
  "arch": "amd64",
  "hardware": "proxmox-vm",
  "disks": ["/", "/opt", "/var/lib/docker"],
  "boot": "uefi",
  "network": { "mode": "static", "address": "10.0.0.12/24", "gateway": "10.0.0.1" },
  "install_source": "proxmox template 9000 / manual",
  "stacks": [
    { "name": "wiki", "path": "/opt/wiki", "depends_on": ["wiki-db"], "compose_source": "git" },
    { "name": "wiki-db", "path": "/opt/wiki-db", "image": "mariadb:11", "volumes": ["/opt/wiki-db/data:/var/lib/mysql"] }
  ],
  "ingress": { "nginx": true, "cloudflared_tunnel": "wiki", "public": ["wiki.example.org"] },
  "acceptance": [
    "docker ps shows wiki, wiki-db healthy",
    "curl -fsS https://wiki.example.org returns 200",
    "SQL: SELECT count(*) FROM pages > 0"
  ]
}
```

And `users.json`:

```json
{
  "login": [
    { "name": "deploy", "uid": 1000, "gid": 1000, "groups": ["sudo", "docker"],
      "shell": "/bin/bash", "home": "/home/deploy", "password": "locked" }
  ],
  "service": [
    { "name": "media", "uid": 1001, "gid": 1001, "groups": [],
      "home": "/nonexistent", "shell": "/usr/sbin/nologin" }
  ],
  "groups": [
    { "name": "sudo", "gid": 27 }, { "name": "docker", "gid": 988 },
    { "name": "deploy", "gid": 1000 }, { "name": "media", "gid": 1001 }
  ]
}
```

## Bootstrap kit (exists before the disaster)

Store outside the UrBackup server — password manager file, printed copy, or encrypted
USB:

- SSH private keys for the admin account; console/IPMI/Proxmox/provider credentials for
  each machine.
- The UrBackup API admin password and the ntfy token (or ability to regenerate them).
- Cloudflare API token (DNS), cloudflared tunnel credentials/tokens, `certbot` account
  key or ability to re-register.
- Headscale pre-auth keys (or headscale admin access) and Tailscale node auth keys.
- Database superuser passwords for each engine (or the credential files that hold them).
- Disk-encryption keys / LUKS passphrases for any encrypted volume.
- Git host access token, if stacks are deployed from a repository.
- A copy of the restore inventory from the latest backup, in case the backup server
  itself is down.

## Phase 1 — Deploy the OS

1. Pick the target (same VM template or hardware class). Choose the snapshot to restore
   from: `/backups/<client>/<YYMMDD-HHMM>/`, newest with a passing verify and drill.
2. Install the **same distro release and architecture** as `restore.json` (`distro`,
   `arch`). Minimal install; no role packages the runbook installs later.
3. Set hostname from the inventory. Timezone: match the server (UTC unless the host had
   a local zone); this keeps filenames and logs consistent.
4. Network: static address/gateway/DNS from the inventory, or the DHCP reservation under
   the same MAC. Verify `ping` and DNS before continuing.
5. Storage: create the mount points and filesystems from `disks`. If the host had LUKS,
   unlock with the key from the kit; if it had ZFS/BTRFS/RAID, create the pool/array
   fresh — **do not** restore filesystem metadata from the backup. Mount `/opt`, `/srv`,
   `/var/lib/docker` before any restore step writes to them.
6. Fresh `/etc/machine-id` (do not restore the old one). UEFI or BIOS boot as originally
   configured.
7. Create the admin account with its original UID, install the SSH key from the kit,
   enable `sudo`. Verify login over SSH from the management network.
8. Time sync (`systemd-timesyncd` or `chrony`) before installing packages.

## Phase 2 — Harden SSH and firewall

1. `sshd`: `PermitRootLogin no`, `PasswordAuthentication no`, `AllowUsers` as before if
   used. Either keep the host keys (restore `etc/ssh/ssh_host_*` from the backup so
   `known_hosts` stays valid) or regenerate and accept the warning; restore the old keys
   only if they were not exposed.
2. Firewall: read the previous ruleset from `network.txt`, then write the rules for this
   machine rather than copying the dump blindly (interfaces and Docker bridges may
   differ). Default deny inbound; allow SSH from management; allow 80/443 only where the
   host previously served them; allow the Docker bridge. Keep a temporary allow rule
   open until phase 8 succeeds.
   Use the same firewall as before, which `network.txt` shows:

   - **ufw:** `ufw allow from <management net> to any port 22`, then `ufw enable`.
   - **firewalld:** recreate the zones, services and ports with
     `firewall-cmd --permanent`, then `firewall-cmd --reload`.
   - **csf (the cPanel host):** install csf, restore `/etc/csf/` from the backup and
     check the interface names and port lists. Leave `TESTING = "1"` until access is
     confirmed. Its Docker post-hook is applied in phase 8.
3. Install `fail2ban` only if `packages.txt` had it.
4. Leave automatic updates (`unattended-upgrades` or `dnf-automatic`) disabled until
   the restore is finished; enable in phase 9.

## Phase 3 — Required software

Three sources, in this order:

1. **`packages.txt`** from the inventory: the packages installed on request. Use the
   command for the host's distro (`distro` in `restore.json`).

   ```bash
   # Debian, Ubuntu
   xargs -r apt-get install -y --no-install-recommends < /path/to/restore-inventory/packages.txt
   # RHEL, AlmaLinux, Rocky, Fedora (use yum on release 7)
   xargs -r dnf install -y --setopt=install_weak_deps=False < /path/to/restore-inventory/packages.txt
   ```

   Filter out packages that no longer exist in the current release; note the skips for
   the final report. `packages.txt` gives names, not versions — if exact versions
   matter, pin them from the host's package-history export.
2. **Explicit list in `restore.json`** for things that are not in `packages.txt`, or
   come from a third-party repository: Docker Engine + compose plugin (installed from
   Docker's repo, pinned major version), `nginx`, `certbot`, `sqlite3`,
   `postgresql-client`, `mariadb-client`, `cloudflared`, the UrBackup client,
   `headscale`/`tailscale`.
3. **`nonpkg.txt`**: binaries under `/usr/local/bin`, `/opt/*/bin`, snap or flatpak
   packages. Reinstall each from its upstream installer; do not copy old binaries from
   the backup.

Docker: install Engine, add the admin user to `docker`, restore
`/etc/docker/daemon.json` from the backup if it existed, then `docker info` must
succeed. Do **not** restore `/var/lib/docker` over a fresh install unless the same
Engine version was used; prefer restoring only `volumes/` (see phase 5).

## Phase 4 — Accounts and machine configuration

1. Create groups and service accounts from `users.json` with their original `uid`/`gid`
   **before** restoring any files, so ownership resolves. Skip accounts the packages
   already created (`id <name>`), but check the UID/GID matches the inventory — Docker's
   `PUID`/`PGID` users (e.g. 981) must not silently change.

   ```bash
   groupadd -g <gid> <name>
   useradd -u <uid> -g <gid> -G <groups> -d <home> -s <shell> -m <name>
   ```

2. Do **not** bulk-copy `/etc/passwd`, `/etc/shadow`, `/etc/group` over the fresh
   system. Reconcile from the inventory; carry password hashes only where login by
   password was actually used (`chpasswd -e`), and lock the rest.
3. Restore `/home` with numeric ownership, then re-apply `authorized_keys` from the kit
   (the backup copy may contain keys that were rotated).

   ```bash
   BK=/backups/<client>/<YYMMDD-HHMM>
   rsync -aHAX --numeric-ids "$BK/home/" /home/
   ```

4. Restore selected `/etc` paths from the backup: `nginx`, `cloudflared`, `docker`,
   `systemd/system`, `cron*`, `sudoers.d`, `logrotate.d`, `urbackup`, plus host-specific
   files listed in `configs`. Review each before enabling — a config that names an old
   interface or old disk will not work.
5. **Never restore from the backup:** `/etc/fstab`, `/etc/machine-id`,
   netplan/`interfaces`/`systemd-networkd` files, `/etc/resolv.conf`, udev rules that
   name old hardware. Re-create them from the inventory.
6. Restore `systemd` enabled state from `systemd.txt` (`systemctl enable --now` only for
   units whose packages are installed).
7. `sudo`/groups: confirm the admin account can still `sudo` after the restore.

## Phase 5 — Restore container files

The backup tree mirrors absolute paths without the leading slash (`/opt/foo` →
`opt/foo`). Treat the snapshot as read-only and copy out of it.

1. Restore application directories for each stack in `restore.json` (usually
   `/opt/<stack>`, sometimes `/srv`):

   ```bash
   rsync -aHAX --numeric-ids "$BK/opt/<stack>/" /opt/<stack>/
   ```

   Check ownership with `ls -ln` against the inventory; check a sample file for xattrs
   (`getfattr -d`) if the backup is known to carry them.
2. Compose files and `.env` files come from the backup; if the stack is deployed from
   git, restore from the repository instead and diff against the backup copy to catch
   hand edits.
3. **Docker data:** if `/var/lib/docker` was backed up, restore only `volumes/` (named
   volumes) and let the images be pulled again by the compose files. Restoring
   `overlay2/` across Engine versions produces layer mismatches.
   Portainer-deployed stacks have no compose file under `/opt`. Theirs are in the
   Portainer server's data volume, under `compose/<stack id>/`; `docker.txt` shows which
   id belongs to which project. See [Portainer
   stacks](Urbackup-Prefile#portainer-stacks). Restore that volume before first starting
   Portainer.
4. **Portainer:** if Portainer is only a viewer, start it after the stacks or not at
   all. If it owns the stack definitions, restore its data volume (or database) from the
   backup, start it, and confirm the stacks list matches `restore.json`. If stacks are
   meant to be recreated from git, do that instead and treat the Portainer database as
   disposable.
5. Confirm permissions on bind mounts (e.g. media ownership); fix with `chown` per
   inventory, not blanket `chmod 777`.

## Phase 6 — Restore the databases

Start **only** the database containers first (no applications), with empty data volumes,
on the same image versions as before (`test_image` in the manifest or `image` in
`restore.json`). Wait for health.

Dumps are the newest per database from the chosen snapshot (older ones in the same
directory are pre-rotation history). One dump per engine cluster or database, as
follows.

**Postgres** (`pg_dumpall` plain SQL, optional `.gz`):

```bash
# fresh cluster, superuser = role that owns the objects (e.g. immich)
gunzip -c "$BK/home/db-backups/<db>.<ts>.psql.gz" \
  | docker exec -i <container> psql -U <superuser> -d postgres -v ON_ERROR_STOP=1
```

This recreates roles and databases from the dump. The image must match the one the
cluster ran (`test_image`, e.g. immich's vectorchord build — a plain `postgres` image
lacks the extension). Verify: list databases, then `SELECT count(*)` on one application
table per database.

**MariaDB** (`mariadb-dump --all-databases`, optional `.gz`):

```bash
gunzip -c "$BK/home/db-backups/<db>.<ts>.sql.gz" \
  | docker exec -i <container> mariadb -uroot -p"$MARIADB_ROOT_PASSWORD"
```

Restore into a fresh volume on the same major version. `--all-databases` includes the
`mysql` system database; importing into a different major version is where this breaks
most often — check the dump header for the version before importing.

**SQLite** (`.dump` text produced by `sqlite3 ... .dump`, or a binary file):

- Text dump: the manifest's `prefix` maps the mangled filename
  `_opt_komga_database_sqlite.<ts>.sqlite.gz` back to the target path
  (`/opt/komga/database.sqlite`). Create the parent directory, then:

  ```bash
  gunzip -c "$BK/home/db-backups/<mangled>.<ts>.sqlite.gz" \
    | sqlite3 /opt/komga/database.sqlite
  ```

  Confirm `PRAGMA integrity_check` returns `ok` and the table count is non-zero. Do not
  copy the old `-wal`/`-shm` files.
- Binary file: copy to the target path with correct ownership, then integrity-check.

Record every restore that fails and fall back to the previous snapshot's dump only after
noting it in the final report — a failed dump is a finding, not a step to hide.

## Phase 7 — Deploy the stacks

1. Order per `depends_on` in `restore.json`: databases first (already up), then
   backends, then frontends and proxies.
2. For each stack: `docker compose config -q` first, then `docker compose up -d`, then
   check logs and health.
3. Confirm no application started before its database import (apps that migrate or seed
   data on first start will fight the imported state).
4. Restart policies and logging from the compose files. Verify with `docker ps --format`
   that everything expected is `Up` not `Restarting`.

## Phase 8 — Establish connectivity

1. **nginx:** restore the site files and snippets from the backup, `nginx -t`, reload.
   Certificates under `/etc/letsencrypt` may be restored, but re-issuing with `certbot`
   is usually cleaner after the host is reachable. Check `nginx -s reload` and a local
   `curl -H 'Host: <site>'`.
2. **cloudflared:** install the service, restore `/etc/cloudflared/<uuid>.json` and
   `config.yml`, enable the unit. Confirm the tunnel is "healthy" in Cloudflare and that
   the public hostname returns through the tunnel. DNS CNAME records live in Cloudflare,
   not on the host — they survive as long as the tunnel UUID is unchanged.
3. **Headscale / Tailscale:** if this host runs the headscale control server, restore
   its database (SQLite dump or Postgres) before starting the service, then start it and
   confirm nodes are still registered. If this is a client node, join with a pre-auth
   key from the kit: `tailscale up --login-server https://<headscale> --authkey <key>`.
4. **Firewall:** tighten to the final ruleset now that ingress paths are confirmed. On
   the csf host, now that Docker is running, restore the post-hook (`csfpost.sh`, at the
   path named in `network.txt`), make it executable, run `csf -r`, and confirm that
   containers still reach the network. Set `TESTING = "0"` once access works.
   Check `docker ps` published ports against what the firewall allows — Docker bypasses
   some host firewall rules, so look at the published bindings directly.
5. **UrBackup client:** install the client and restore its identity file from the backup
   (typically `/var/lib/urbackup/client_id`) so the server sees the same client and
   keeps its backup history. Configure it against the server, start the service, and
   confirm the client appears online in the server UI.
6. **Other services** listed in `restore.json`: reverse proxies, cron jobs, monitoring
   agents, ntfy notifications.

## Phase 9 — Verify and hand back

Run the acceptance checks from `restore.json` — these are host-specific by design (a URL
returning 200, a container healthy, a table row count, a mounted media path listing
files).

1. `docker ps` shows every stack from the inventory running and healthy.
2. Every public hostname answers through its actual path (nginx, tunnel); internal
   hostnames answer over headscale.
3. Database spot checks per application (a row count or a known record).
4. Firewall: scan from outside for ports that must be closed; verify management access
   still works.
5. Backup: trigger a manual incremental file backup from the UrBackup UI; confirm it
   succeeds, and confirm the `ubverify` verify pass and its low-priority notification.
6. If the monthly drill schedule is enabled, run one drill by hand for the restored host
   (`ubverify.py --client <client> drill --keep-workdir`) to prove the new backup set is
   restorable.
7. Clean up: remove the temporary installer account and temporary firewall allows;
   rotate any password typed into a console; enable unattended upgrades; note every
   deviation from the inventory in the report.

## Special cases

**The UrBackup server host itself.** It cannot restore itself from its own backups. It
needs: a copy of the server database and configuration (`/var/urbackup`,
`backup_server.db` — wherever the server keeps its state) and an offsite/second copy of
the backup storage. Procedure: provision OS → install the UrBackup server container →
restore its server state and point it at the restored storage → verify clients reconnect
→ only then restore the server host's own stacks from its client backups. Its own `/opt`
and databases are in its own client backup, so phase 4–8 then apply normally.

**The Raspberry Pi / arm64 host.** Same phases, but the OS image is board-specific:
re-flash the same distro release, apply `/boot/firmware/config.txt` and overlay settings
from the backup (they are small and hardware-specific), and make sure all container
images have arm64 variants (check `restore.json` `image` entries). `headscale` on arm64
is a plain binary.

**The workstation.** No containers: phases 1–4 and 8–9. Restore `/home` (dotfiles,
browser profiles, project files) and the manual package list (which will include desktop
packages, an office suite, etc.). Skip Docker, Portainer, and the database phases unless
docker was in the inventory. `/etc` restores that matter: `network` (re-create), `cups`,
`sshd`, `sudoers.d`.

**Hosts with no databases or no ingress.** Skip the corresponding phase — the manifest
already marks absent dump kinds and the inventory marks `nginx: false`/no tunnel. Do not
invent empty steps.

## Restore path as automation

`ubverify.py drill` already restores files and databases into scratch locations and
validates them. The same code could run as `ubverify.py restore --client <name> --backup
<ts> --dest /mnt/target` writing into a mounted target filesystem (file copy + dump
materialisation), while phases 1–4 (OS, packages, accounts) stay manual/Ansible until
those are exported from the same inventory. This needs a decision on target layout and
whether package/account creation moves into scripts.
