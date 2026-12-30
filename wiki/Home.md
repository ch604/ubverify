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

## Contents

- **Getting started**
  - [Quick start](Quick-Start)
  - [How it works and scheduling](How-It-Works)
- **Setting up checks**
  - [Manifest reference](Manifest)
  - [Required list from server settings](Required-From-Server)
  - [Configuration reference](Configuration)
- **What it does**
  - [Verification](Verification)
  - [Restore drill](Restore-Drill)
  - [Notifications](Notifications)
- **Running it**
  - [CLI usage](CLI-Usage)
  - [Restore runbook](Restores)
  - [Troubleshooting](Troubleshooting)
  - [Trust boundaries and limitations](Trust-Boundaries)
- **Extras**
  - [urbackup_prefilebackup](Urbackup-Prefile)
  - [ub_multiline.js](Tampermonkey)
- [Development](Development)
