# CLI usage

Options go **before** the subcommand, except `--keep-workdir`:

```text
ubverify.py [options] verify
ubverify.py [options] drill [--keep-workdir]
ubverify.py [options] print-config
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--client NAME` | all clients | only this client |
| `--manifest PATH` | `MANIFEST` | manifest file or directory |
| `--pick latest\|oldest` | `latest` | which backup to use (`verify`, `drill`) |
| `--min-age MIN` | `MIN_AGE_MIN` | minutes a backup must be untouched (`verify`, `drill`) |
| `--[no-]required-from-server` | `REQUIRED_FROM_SERVER` | take `required` from the server (`verify`, `print-config`) |

For example, inside the running container:

```bash
docker exec -ti ubverify python3 ubverify.py --client my-client verify
```

- Without `--client`, every client directory under `BACKUP_ROOT` is processed. Hidden
  directories, symlinks, and UrBackup's server-internal directories (`urbackup`,
  `urbackup_tmp_files`, `clients`) are excluded; the `IGNORE_CLIENT_DIRS` env var adds
  further names to that exclusion list.
- `--client` names the client directory under `/backups` exactly and bypasses discovery.
- `verify` and `drill` write one JUnit XML report per client to `/reports`
  (`verify-<client>.xml`, `drill-<client>.xml`), with one test case per check, grouped
  as `ubverify.<client>.<group>` or `ubverify.drill.<client>.<group>`. This is what a CI
  job can consume.
- `verify` and `drill` send their own ntfy (low on success, high on failure) when run by
  hand; the daemon silences them and sends its own. To suppress
  notifications for one run, use `docker exec -e NTFY_TOPIC= ...`.
- `print-config` prints the resolved, merged manifest for each client (including the
  derived `required` list when `--required-from-server` is given) and validates it. It
  is the fastest way to see what the verifier will do.

Exit status: `0` passed, `1` check failures, `2` manifest or configuration error.
