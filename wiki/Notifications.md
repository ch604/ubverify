# Notifications

All notifications go to one ntfy topic (`NTFY_URL/TOPIC`, default `https://ntfy.sh`), with
`Authorization: Bearer $NTFY_TOKEN` when a token is set.

**Low priority** on a clean completed backup (file or image timestamp advanced):

- host name;
- free disk space on the backup volume;
- storage used by that host, split into files and images, from UrBackup's usage API;
- the verification verdict.

**High priority** on:

- UrBackup reporting `file_ok` or `image_ok` false;
- any `ubverify.py verify` failure for the affected host;
- a restore drill failure;
- a client with no new backup for longer than `STALE_DAYS`;
- the poller being unable to reach the UrBackup API for 6 hours.

Notification failures are logged and never stop the daemon.
