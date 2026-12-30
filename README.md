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

The UrBackup server itself is unmodified.

## Quick start

You need Docker with the compose plugin on the UrBackup server, and at least one client
with a finished **file** backup.

```bash
mkdir -p /opt/ubverify && cd /opt/ubverify
wget https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/docker-compose.yml
wget -O manifest.json https://raw.githubusercontent.com/ch604/ubverify/refs/heads/main/manifest.json.example
# edit both files, then:
chmod 600 docker-compose.yml
docker compose up -d
```

Follow the [full quick start][quick-start] for what to change in each file and how to
test your manifest before relying on it.

## Documentation

Everything else is in [the wiki][wiki]:

- [Manifest reference][manifest]: what to check for each client
- [Configuration][configuration]: mounts and environment variables
- [Verification][verification] and [restore drill][restore-drill]
- [Troubleshooting][troubleshooting]
- [Development][development]

## Extras

- [`ub_multiline.js`][tampermonkey]: a browser script that makes long path lists in the
  UrBackup web interface easier to edit.
- [`urbackup_prefilebackup`][urbackup-prefile]: a script for your **clients** that dumps
  Postgres, MariaDB and SQLite databases before each backup. The page lists the matching
  manifest patterns.

[quick-start]: https://github.com/ch604/ubverify/wiki/Quick-Start
[wiki]: https://github.com/ch604/ubverify/wiki
[manifest]: https://github.com/ch604/ubverify/wiki/Manifest
[configuration]: https://github.com/ch604/ubverify/wiki/Configuration
[verification]: https://github.com/ch604/ubverify/wiki/Verification
[restore-drill]: https://github.com/ch604/ubverify/wiki/Restore-Drill
[troubleshooting]: https://github.com/ch604/ubverify/wiki/Troubleshooting
[development]: https://github.com/ch604/ubverify/wiki/Development
[tampermonkey]: https://github.com/ch604/ubverify/wiki/Tampermonkey
[urbackup-prefile]: https://github.com/ch604/ubverify/wiki/Urbackup-Prefile
