# Required list from server settings

Hand-maintained `required` lists drift from what is actually configured in the UrBackup
UI. With `REQUIRED_FROM_SERVER=1` in the environment (off by default), both the daemon and
`ubverify.py` read the client's server-side
**Default directories to backup** setting (`default_dirs`, including group/global inheritance)
through the API and derive the `required` globs from it. For a single manual run, use
`--required-from-server`, or `--no-required-from-server` to override the environment:

```bash
docker exec -ti ubverify python3 ubverify.py \
  --client host-a --required-from-server verify
docker exec -ti ubverify python3 ubverify.py \
  --client host-a --required-from-server print-config
```

How the mapping works:

- It **replaces the manifest's `required` for that run only**. `flat_files`, `configs`,
  `nginx_configs` and `dumps` always come from the manifest, since those encode content
  intent, not just presence.
- Each configured path is mapped **from itself only**: recording `/home/db-backups/`
  yields a requirement for `home/db-backups/**/*`, never a synthesised `home/**/*`. The
  parent folder is only present in the snapshot if `/home/` is separately backed up.
- Storage layout depends on what else the client backs up. With only `/home/db-backups/`
  configured, the tree may be stored directly as `db-backups/` (`home/` is not in the backup),
  while a client that also backs up `/home/` stores `home/db-backups/`. Each entry is therefore
  probed against the selected backup, in order:
  1. `<rel>` exists as a file → exact pattern `<rel>`;
  2. `<rel>/` exists as a directory → `<rel>/**/*`;
  3. the basename alone exists as a file or directory → leaf pattern (parent stripped, reason
  logged);
  4. neither exists → the pattern `<rel>/**/*` is kept and fails the structure check loudly,
  showing which entry could not be located.
- Windows paths (`C:\...`) cannot be derived and are skipped with an error. Derived patterns
  pass the same strict validation as manifest patterns.
- The manifest's `required` is kept (with a log line) whenever the API is unreachable,
  `default_dirs` is empty (e.g. the directories are configured on the client itself, where
  the server cannot read them) or nothing is derivable. `print-config` with the flag shows
  the exact list that verify will use.
- With this enabled, `required` can be left out of the manifest, but it is then no longer
  there as a fallback. If a client ends up with no list at all, `verify` logs a `WARN` (also
  shown in `docker compose logs ubverify`) and runs the other checks. An explicit
  `"required": []` disables the check without a warning.
