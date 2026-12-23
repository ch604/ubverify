#!/usr/bin/env python3
"""ubverify.py - validate UrBackup backup contents and run restore drills.

  ubverify.py verify       [--client NAME] [--pick latest|oldest] [--min-age N]
                           [--manifest PATH] [--[no-]required-from-server]
  ubverify.py drill        [--client NAME] [--pick latest|oldest] [--keep-workdir]
                           [--manifest PATH]
  ubverify.py print-config [--client NAME] [--manifest PATH]

Flags (--manifest, --client, --pick, --min-age) go BEFORE the subcommand.

Exit codes: 0 = all checks passed, 1 = check failures, 2 = manifest/config error.
"""

import argparse
import configparser
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager

import crossplane
import yaml

from ubcommon import (
    BACKUP_ROOT,
    DRILL_DIR,
    MANIFEST,
    MIN_AGE_MIN,
    REPORT_DIR,
    REQUIRED_FROM_SERVER,
    SCAN_LIMIT,
    Checks,
    ManifestError,
    backup_time,
    cfg_patterns,
    derive_required,
    discover_clients,
    dump_patterns,
    dump_time,
    expand,
    get_client_default_dirs,
    host_cfg,
    latest_per_prefix,
    load_manifest,
    log,
    materialize,
    ntfy,
    open_server,
    parse_default_dirs,
    pick_backup,
    plain_file,
    read_head,
    read_tail,
    scan_for,
    sha256,
)

# Limit between a backup and its newest dump when dump_max_age_days is unset.
DEFAULT_DUMP_MAX_AGE_DAYS = 2

# Expected when restoring into a fresh cluster: the superuser already exists, a
# single-database dump lacks its roles, and --clean drops things not there yet.
PG_BENIGN_ERROR_RE = re.compile(
    r'role "[^"]*" (already exists|does not exist)'
    r'|database "[^"]*" (already exists|does not exist)'
    r"|current user cannot be dropped"
)


class DrillError(Exception):
    """A restore step failed; the message goes into the report."""


def run_cmd(cmd, stdin=None):
    """Run a command, reporting a missing executable as exit status 127."""
    try:
        return subprocess.run(
            cmd,
            check=False,
            stdin=stdin,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]} CLI not found")


# ========================================================== content checks

STRICT_CONF = {".json", ".toml", ".ini", ".cfg", ".yaml", ".yml", ".xml"}


def parse_config(f):
    """Parse a config file by extension; return an error or None. Files with
    other extensions are not parsed."""
    if f.suffix.lower() not in STRICT_CONF:
        return None
    try:
        raw = f.read_bytes()
    except OSError as e:
        return f"unreadable: {e}"
    if b"\x00" in raw[:4096]:
        return "looks binary (NUL byte in header)"
    text = raw.decode("utf-8", errors="replace")
    ext = f.suffix.lower()
    try:
        if ext == ".json":
            json.loads(text)
        elif ext == ".toml":
            tomllib.loads(text)
        elif ext in (".ini", ".cfg"):
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            cp.read_string(text)
        elif ext in (".yaml", ".yml"):
            list(yaml.safe_load_all(text))
        elif ext == ".xml":
            ET.fromstring(text)
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def check_required(root, patterns, checks, group):
    for pat in patterns:
        n = len(expand(root, [pat]))
        checks.add(group, f"required {pat}", n > 0, f"{n} file(s)")


def check_flat(root, patterns, checks, group, max_age_days=None):
    if not patterns:
        log(f"[{group}] flat_files not configured or empty; skipping")
        return
    files = expand(root, patterns)
    bad, total, newest = [], 0, 0.0
    for f in files:
        st = f.stat()
        total += st.st_size
        newest = max(newest, st.st_mtime)
        if st.st_size == 0:
            bad.append(f"{f.relative_to(root)}: empty")
    checks.add(
        group,
        "flat files non-empty",
        bool(files) and not bad,
        f"{len(files)} file(s), {total / 2**20:.1f} MiB"
        + (f"; {bad[:5]}" if bad else ""),
    )
    if files and max_age_days:
        age = (time.time() - newest) / 86400
        checks.add(
            group,
            "flat files freshness",
            age <= max_age_days,
            f"newest is {age:.1f} d old (limit {max_age_days})",
            warn=True,
        )


def parse_nginx(f):
    """Syntax-check one nginx file; return an error or None. Includes are not
    followed and context is not checked, so site files and snippets work alone."""
    try:
        with open(f, "rb") as fh:
            if any(b"\x00" in chunk for chunk in iter(lambda: fh.read(1 << 20), b"")):
                return "looks binary (contains NUL bytes)"
        result = crossplane.parse(
            str(f), single=True, check_ctx=False, check_args=False
        )
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    if result["status"] == "ok":
        return None
    errors = [e["error"].replace(f" in {f}:", " on line ") for e in result["errors"]]
    # crossplane reports a directive cut off by the end of the file as ""
    return errors[0] or "unexpected end of file, unterminated directive"


# manifest key -> function returning an error message or None for one file
CONFIG_PARSERS = {"configs": parse_config, "nginx_configs": parse_nginx}


def check_configs(root, cfg, checks, group):
    for key, parse in CONFIG_PARSERS.items():
        label = key.replace("_", " ")
        patterns = cfg_patterns(cfg, key)
        if not patterns:
            log(f"[{group}] {key} not configured or empty; skipping")
            continue
        files = expand(root, patterns)
        if not files:
            checks.add(group, f"{label} present", False, "no files matched")
            continue
        bad = []
        for f in files:
            err = "empty" if f.stat().st_size == 0 else parse(f)
            if err:
                bad.append(f"{f.relative_to(root)}: {err}")
        checks.add(
            group,
            f"{label} valid",
            not bad,
            f"{len(files)} file(s)" if not bad else "; ".join(bad[:5]),
        )


def select_dumps(root, cfg, kind, checks, group):
    """The newest dump per database for one kind. Configured patterns that match
    nothing are a failure: that is what a failed dump job looks like."""
    patterns = dump_patterns(cfg, kind)
    if not patterns:
        log(f"[{group}] {kind} dumps not configured; skipping")
        return []
    files = expand(root, patterns)
    if not files:
        checks.add(
            group,
            f"{kind} dumps present",
            False,
            f"no files matched {patterns}; use [] to disable",
        )
        return []
    return latest_per_prefix(files, group, kind)[0]


def check_dump_age(f, kind, backup, max_age_days, checks, group):
    age = (backup_time(backup) - dump_time(f)) / 86400
    if age > max_age_days:
        checks.add(
            group,
            f"{kind} {f.name} freshness",
            False,
            f"newest dump is {age:.1f} d older than the backup "
            f"(limit {max_age_days}; set dump_max_age_days to change)",
        )


def check_sql_text(f, trailer_ok):
    """Check a plain SQL dump; return (ok, detail). trailer_ok receives the
    head and tail of the dump and says whether it was written to the end."""
    if f.stat().st_size == 0:
        return False, "dump is empty (0 bytes); did the dump command fail?"
    if b"CREATE TABLE" not in scan_for(f, [b"CREATE TABLE"]):
        hint = ""
        if SCAN_LIMIT:
            hint = (
                f" (scanned {SCAN_LIMIT // 2**20} MiB; set "
                f"SCAN_LIMIT_MB=0 for unlimited)"
            )
        return False, f"no CREATE TABLE in scan window{hint}"
    if not trailer_ok(read_head(f), read_tail(f)):
        return False, "end-of-dump marker missing; dump is truncated or corrupt"
    return True, "CREATE TABLE and end-of-dump marker present"


def postgres_trailer_ok(head, tail):
    # pg_dumpall embeds complete pg_dump outputs, so it needs its own marker
    if b"PostgreSQL database cluster dump" in head:
        return b"PostgreSQL database cluster dump complete" in tail
    return b"PostgreSQL database dump complete" in tail


def sqlite_trailer_ok(_head, tail):
    return tail.rstrip().endswith(b"COMMIT;")


def check_pg_archive(f):
    """Check a custom-format dump; return (ok, detail)."""
    with plain_file(f) as path:
        toc = run_cmd(["pg_restore", "--list", str(path)])
        if toc.returncode != 0:
            return False, toc.stderr.strip()[:300] or "pg_restore --list failed"
        # the table of contents is at the start; read all data to spot truncation
        data = run_cmd(["pg_restore", "--file=/dev/null", str(path)])
        if data.returncode != 0:
            return False, data.stderr.strip()[:300] or "pg_restore failed"
    tables = sum(
        1
        for ln in toc.stdout.splitlines()
        if re.match(r"^\d+;.*\sTABLE\s(?!DATA\s)", ln)
    )
    return tables > 0, f"custom format, {tables} table(s) in TOC"


def check_postgres(f):
    if read_head(f, 5) == b"PGDMP":
        return check_pg_archive(f)
    return check_sql_text(f, postgres_trailer_ok)


def check_mariadb(f):
    head = read_head(f)
    has_hdr = b"MariaDB dump" in head or b"MySQL dump" in head
    has_tbl = b"CREATE TABLE" in scan_for(f, [b"CREATE TABLE"])
    has_end = b"Dump completed" in read_tail(f)
    return (
        has_hdr and has_tbl and has_end,
        f"header={has_hdr} tables={has_tbl} trailer={has_end}",
    )


def inspect_sqlite(path):
    """Integrity-check a binary SQLite database; return (ok, detail)."""
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        tables = con.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
    finally:
        con.close()
    return integrity == "ok" and tables > 0, f"integrity={integrity}, tables={tables}"


def check_sqlite(f):
    if read_head(f, 16).startswith(b"SQLite format 3"):
        with plain_file(f) as path:
            return inspect_sqlite(path)
    return check_sql_text(f, sqlite_trailer_ok)


DUMP_CHECKS = {
    "postgres": check_postgres,
    "mariadb": check_mariadb,
    "sqlite": check_sqlite,
}


def check_dumps(root, cfg, checks, group):
    max_age = cfg.get("dump_max_age_days") or DEFAULT_DUMP_MAX_AGE_DAYS
    for kind, check in DUMP_CHECKS.items():
        for f in select_dumps(root, cfg, kind, checks, group):
            try:
                ok, detail = check(f)
            except Exception as e:
                ok, detail = False, f"{type(e).__name__}: {e}"
            checks.add(group, f"{kind} {f.name}", ok, detail)
            check_dump_age(f, kind, root, max_age, checks, group)


def verify_backup(root, cfg, checks):
    check_required(root, cfg_patterns(cfg, "required"), checks, "structure")
    check_flat(
        root,
        cfg_patterns(cfg, "flat_files"),
        checks,
        "files",
        max_age_days=cfg.get("max_age_days"),
    )
    check_configs(root, cfg, checks, "configs")
    check_dumps(root, cfg, checks, "dumps")


# ------------------------------------- required list from server settings


def apply_server_required(cfg, client, backup, srv):
    """Replace cfg['required'] with globs derived from the client's server-side
    'Default directories to backup'.  Falls back to the manifest on any
    failure (API unavailable, empty default_dirs, undeliverable path)."""
    if srv is None:
        log(f"[structure] API unavailable; manifest required kept for {client}")
        return
    raw = get_client_default_dirs(srv, client)
    if not raw:
        log(
            f"[structure] server default_dirs empty (client-managed?); "
            f"manifest required kept for {client}"
        )
        return
    entries = parse_default_dirs(raw)
    pats, errs = derive_required(backup, entries)
    for e in errs:
        log(f"[structure] default_dirs: {e}")
    if not pats:
        log(
            f"[structure] no required globs derivable from default_dirs; "
            f"manifest required kept for {client}"
        )
        return
    cfg["required"] = pats
    log(
        f"[structure] required: {len(pats)} entries from server default_dirs "
        f"for {client}: {', '.join(pats)}"
    )


# ========================================================= restore drill


def docker(*args, stdin=None):
    return run_cmd(["docker", *args], stdin=stdin)


def wait_cmd(cmd, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        if run_cmd(cmd).returncode == 0:
            return True
        time.sleep(2)
    return False


@contextmanager
def drill_container(kind, image, env, ready_cmd):
    """Run a throwaway, network-isolated database container and yield its name."""
    cname = f"ubverify-drill-{kind}-{uuid.uuid4().hex[:10]}"
    try:
        r = docker(
            "run", "-d", "--rm", "--network=none", "--name", cname, "-e", env, image
        )
        if r.returncode != 0:
            raise DrillError(r.stderr.strip()[:300] or "docker run failed")
        if not wait_cmd(["docker", "exec", cname, *ready_cmd]):
            raise DrillError(f"{image} did not become ready in 120 s")
        yield cname
    finally:
        docker("rm", "-f", "-v", cname)


def drill_flat(root, cfg, checks, group, work):
    pats = [p for k in ("flat_files", *CONFIG_PARSERS) for p in cfg_patterns(cfg, k)]
    if not pats:
        log(f"[{group}] no flat_files/configs configured; skipping file restore")
        return
    dst_root, copied, mismatched = work / "restored", 0, []
    for pat in pats:
        for f in expand(root, [pat]):
            rel = f.relative_to(root)
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst)
            copied += 1
            if sha256(f) != sha256(dst):
                mismatched.append(str(rel))
    checks.add(
        group,
        "restore flat files + configs",
        copied > 0 and not mismatched,
        f"{copied} file(s) copied"
        + (f"; checksum mismatch: {mismatched[:5]}" if mismatched else ""),
    )
    check_configs(dst_root, cfg, checks, group)


def query_count(*cmd):
    r = docker("exec", *cmd)
    if r.returncode != 0:
        raise DrillError(f"count query failed: {r.stderr.strip()[:300]}")
    return int(r.stdout.strip() or 0)


def pg_restore_errors(stderr):
    """ERROR lines from a psql restore that mean data or schema was lost."""
    return [
        ln
        for ln in stderr.splitlines()
        if "ERROR:" in ln and not PG_BENIGN_ERROR_RE.search(ln)
    ]


def count_pg_tables(cname):
    """Non-system tables across all databases; pg_dumpall restores into many."""
    psql = (cname, "psql", "-U", "postgres", "-tA")
    r = docker(
        "exec", *psql, "-c", "SELECT datname FROM pg_database WHERE NOT datistemplate"
    )
    if r.returncode != 0:
        raise DrillError(f"listing databases failed: {r.stderr.strip()[:300]}")
    return sum(
        query_count(
            *psql,
            "-d",
            db,
            "-c",
            "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN "
            "('pg_catalog','information_schema')",
        )
        for db in r.stdout.splitlines()
    )


def drill_postgres(src, cfg, work):
    img = (cfg.get("images") or {}).get("postgres") or "postgres:17"
    mat = materialize(src, work)
    # The image's init phase runs a socket-only server, so wait for TCP.
    ready = ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
    with drill_container("pg", img, "POSTGRES_HOST_AUTH_METHOD=trust", ready) as cname:
        if read_head(mat, 5) == b"PGDMP":  # custom format
            r = docker("exec", cname, "createdb", "-U", "postgres", "ubverify_drill")
            if r.returncode != 0:
                raise DrillError(r.stderr.strip()[:300])
            restore = "pg_restore --no-owner --no-privileges -U postgres"
            restore += " -d ubverify_drill"
        else:  # plain SQL
            restore = "psql -q -U postgres -v ON_ERROR_STOP=0"
        with open(mat, "rb") as fh:
            r = docker("exec", "-i", cname, *restore.split(), stdin=fh)
        errors = pg_restore_errors(r.stderr)
        if r.returncode != 0 or errors:
            detail = "\n".join(errors[:5]) or r.stderr.strip()
            raise DrillError(detail[:300] or f"restore exited {r.returncode}")
        n = count_pg_tables(cname)
    return n > 0, f"{n} table(s) after restore into {img}"


def drill_mariadb(src, cfg, work):
    img = (cfg.get("images") or {}).get("mariadb") or "mariadb:11"
    mat = materialize(src, work)
    ready = ["healthcheck.sh", "--connect", "--innodb_initialized"]
    with drill_container(
        "my", img, "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD=1", ready
    ) as cname:
        with open(mat, "rb") as fh:
            r = docker("exec", "-i", cname, "mariadb", stdin=fh)
        if r.returncode != 0:
            raise DrillError(r.stderr.strip()[:300] or f"import exited {r.returncode}")
        n = query_count(
            cname,
            "mariadb",
            "-NBe",
            "SELECT COUNT(*) FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql',"
            "'performance_schema','sys')",
        )
    return n > 0, f"{n} table(s) after restore into {img}"


def drill_sqlite(src, _cfg, work):
    mat = materialize(src, work)
    if read_head(mat, 16).startswith(b"SQLite format 3"):
        return inspect_sqlite(mat)
    target = work / (mat.name + ".rebuilt.db")  # .dump text -> rebuild
    con = sqlite3.connect(target)
    try:
        con.executescript(mat.read_text(errors="replace"))
    finally:
        con.close()
    return inspect_sqlite(target)


DUMP_DRILLS = {
    "postgres": drill_postgres,
    "mariadb": drill_mariadb,
    "sqlite": drill_sqlite,
}


def run_drill(client, backup, cfg, checks, keep_workdir=False):
    work = DRILL_DIR / f"{client}-{backup.name}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        checks.add("drill", "workdir", True, str(work))
        drill_flat(backup, cfg, checks, "drill", work)
        for kind, drill in DUMP_DRILLS.items():
            for f in select_dumps(backup, cfg, kind, checks, "drill"):
                try:
                    ok, detail = drill(f, cfg, work)
                except DrillError as e:
                    ok, detail = False, str(e)
                except Exception as e:
                    ok, detail = False, f"{type(e).__name__}: {e}"
                checks.add("drill", f"{kind} restore {f.name}", ok, detail)
    finally:
        if keep_workdir:
            log(f"keeping workdir {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


# ================================================================== CLI


def clients_from_args(args):
    if args.client:
        return [args.client]
    cl = discover_clients()
    if not cl:
        log(f"no clients discovered under {BACKUP_ROOT}")
    return cl


def run_clients(args, mode, title, min_age, action):
    """Run action(client, backup, cfg, checks) per client; report and notify."""
    manifest = load_manifest(args.manifest)
    suite = "ubverify" if mode == "verify" else f"ubverify.{mode}"
    failed = 0
    for client in clients_from_args(args):
        cfg = host_cfg(manifest, client)
        backup = pick_backup(client, args.pick, min_age)
        checks = Checks()
        if backup is None:
            checks.add(
                "structure", "backup present", False, f"no backup found for {client}"
            )
        else:
            checks.add("structure", "backup selected", True, str(backup))
            try:
                action(client, backup, cfg, checks)
            except Exception as e:  # one bad client must not stop the others
                checks.add(
                    "structure", f"{mode} completed", False, f"{type(e).__name__}: {e}"
                )
        checks.junit(REPORT_DIR / f"{mode}-{client}.xml", suite=f"{suite}.{client}")
        failures = checks.failures()
        if failures:
            failed += 1
            details = "\n".join(
                f"{c['group']}/{c['name']}: {c['detail']}" for c in failures
            )
            ntfy(
                f"{title} FAILED: {client}",
                f"Backup: {backup}\n{details}",
                priority="high",
                tags="rotating_light",
            )
        else:
            ntfy(
                f"{title} OK: {client}",
                f"Backup: {backup}\n{len(checks.items)} checks passed",
                priority="low",
                tags="white_check_mark",
            )
    log(f"done: {failed} client(s) with {mode} failures")
    return 1 if failed else 0


def cmd_verify(args):
    srv = open_server() if args.required_from_server else None

    def verify(client, backup, cfg, checks):
        if args.required_from_server:
            apply_server_required(cfg, client, backup, srv)
        if cfg.get("required") is None:  # an explicit [] disables it on purpose
            checks.add(
                "structure",
                "required list",
                False,
                f"no required list for {client}; path presence is not checked",
                warn=True,
            )
        verify_backup(backup, cfg, checks)

    return run_clients(args, "verify", "Backup verification", args.min_age, verify)


def cmd_drill(args):
    def drill(client, backup, cfg, checks):
        run_drill(client, backup, cfg, checks, args.keep_workdir)

    return run_clients(args, "drill", "Restore drill", args.min_age, drill)


def cmd_print_config(args):
    manifest = load_manifest(args.manifest)
    srv = open_server() if args.required_from_server else None
    for client in clients_from_args(args):
        cfg = host_cfg(manifest, client)
        if args.required_from_server:
            backup = pick_backup(client, "latest", 0)
            if backup:
                apply_server_required(cfg, client, backup, srv)
        print(f"# {client}")
        print(json.dumps(cfg, indent=2, sort_keys=True))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ubverify")
    ap.add_argument(
        "--manifest",
        default=MANIFEST,
        help="manifest JSON file, or directory of per-host files",
    )
    ap.add_argument("--client", default=None, help="single client (bypasses discovery)")
    ap.add_argument("--pick", choices=("latest", "oldest"), default="latest")
    ap.add_argument(
        "--min-age",
        type=int,
        default=MIN_AGE_MIN,
        metavar="MIN",
        help="minutes a backup must be settled",
    )
    ap.add_argument(
        "--required-from-server",
        action=argparse.BooleanOptionalAction,
        default=REQUIRED_FROM_SERVER,
        help="derive `required` globs from the client's server-side "
        "'Default directories to backup' setting (env: REQUIRED_FROM_SERVER=1)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("verify", help="validate latest backup contents")
    d = sub.add_parser("drill", help="full restore drill into scratch targets")
    d.add_argument("--keep-workdir", action="store_true")
    sub.add_parser("print-config", help="show effective manifest for clients")
    args = ap.parse_args(argv)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if args.cmd == "verify":
            return cmd_verify(args)
        if args.cmd == "drill":
            return cmd_drill(args)
        if args.cmd == "print-config":
            return cmd_print_config(args)
    except ManifestError as e:
        log("manifest error:")
        log(str(e))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
