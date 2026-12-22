#!/usr/bin/env python3
"""ubverify.py - validate UrBackup backup contents and run restore drills.

  ubverify.py verify       [--client NAME] [--pick latest|oldest] [--min-age N]
                           [--manifest PATH] [--required-from-server]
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

import yaml

from ubcommon import (
    BACKUP_ROOT,
    DRILL_DIR,
    MANIFEST,
    MIN_AGE_MIN,
    REPORT_DIR,
    SCAN_LIMIT,
    Checks,
    ManifestError,
    cfg_patterns,
    discover_clients,
    derive_required,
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

# ========================================================== content checks

STRICT_CONF = {".json", ".toml", ".ini", ".cfg", ".yaml", ".yml", ".xml"}


def parse_config(f):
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


def check_configs(root, patterns, checks, group):
    if not patterns:
        log(f"[{group}] configs not configured or empty; skipping")
        return
    files = expand(root, patterns)
    if not files:
        checks.add(group, "configs present", False, "no files matched")
        return
    bad = []
    for f in files:
        if f.stat().st_size == 0:
            bad.append(f"{f.relative_to(root)}: empty")
        elif f.suffix.lower() in STRICT_CONF:
            err = parse_config(f)
            if err:
                bad.append(f"{f.relative_to(root)}: {err}")
    checks.add(
        group,
        "configs valid",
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
    check_configs(root, cfg_patterns(cfg, "configs"), checks, "configs")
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


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True)


def wait_cmd(cmd, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        if subprocess.run(cmd, capture_output=True).returncode == 0:
            return True
        time.sleep(2)
    return False


def start_container(img, cname, containers):
    r = docker("run", "-d", "--rm", "--name", cname, img)
    if r.returncode != 0:
        return None, r.stderr.strip()[:300] or "docker run failed"
    containers.append(cname)
    return cname, None


def drill_flat(root, cfg, checks, group, work):
    pats = cfg_patterns(cfg, "flat_files") + cfg_patterns(cfg, "configs")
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


def drill_postgres(src, cfg, checks, group, work, cname, containers):
    img = (cfg.get("images") or {}).get("postgres") or "postgres:17"
    ready, err = start_container(img, cname, containers)
    if not ready:
        checks.add(group, f"postgres restore {src.name}", False, err)
        return
    if not wait_cmd(["docker", "exec", cname, "pg_isready", "-U", "postgres"]):
        checks.add(
            group,
            f"postgres restore {src.name}",
            False,
            "postgres did not become ready in 120 s",
        )
        return
    mat = materialize(src, work)
    if read_head(mat, 5) == b"PGDMP":  # custom format
        rc = docker(
            "exec",
            cname,
            "psql",
            "-U",
            "postgres",
            "-c",
            "CREATE DATABASE ubverify_drill;",
        )
        if rc.returncode != 0:
            checks.add(
                group, f"postgres restore {src.name}", False, rc.stderr.strip()[:300]
            )
            return
        with open(mat, "rb") as fh:
            rc = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    cname,
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    "ubverify_drill",
                ],
                stdin=fh,
                capture_output=True,
                text=True,
            )
        if rc.returncode != 0 and "error" in rc.stderr.lower():
            checks.add(
                group, f"postgres restore {src.name}", False, rc.stderr.strip()[:300]
            )
            return
    else:  # plain SQL
        with open(mat, "rb") as fh:
            rc = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    cname,
                    "psql",
                    "-U",
                    "postgres",
                    "-v",
                    "ON_ERROR_STOP=0",
                ],
                stdin=fh,
                capture_output=True,
                text=True,
            )
        if rc.returncode != 0 and "could not" in rc.stderr.lower():
            checks.add(
                group, f"postgres restore {src.name}", False, rc.stderr.strip()[:300]
            )
            return
    q = docker(
        "exec",
        cname,
        "psql",
        "-U",
        "postgres",
        "-tAc",
        "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN "
        "('pg_catalog','information_schema')",
    )
    n = int(q.stdout.strip() or 0) if q.returncode == 0 else 0
    checks.add(
        group,
        f"postgres restore {src.name}",
        n > 0,
        f"{n} table(s) after restore into {img}",
    )


def drill_mariadb(src, cfg, checks, group, work, cname, containers):
    img = (cfg.get("images") or {}).get("mariadb") or "mariadb:11"
    ready, err = start_container(img, cname, containers)
    if not ready:
        checks.add(group, f"mariadb restore {src.name}", False, err)
        return
    if not wait_cmd(
        ["docker", "exec", cname, "healthcheck.sh", "--connect", "--innodb_initialized"]
    ):
        checks.add(
            group,
            f"mariadb restore {src.name}",
            False,
            "mariadb did not become ready in 120 s",
        )
        return
    mat = materialize(src, work)
    with open(mat, "rb") as fh:
        rc = subprocess.run(
            ["docker", "exec", "-i", cname, "mariadb"],
            stdin=fh,
            capture_output=True,
            text=True,
        )
        if rc.returncode != 0:
            checks.add(
                group, f"mariadb restore {src.name}", False, rc.stderr.strip()[:300]
            )
            return
    q = docker(
        "exec",
        cname,
        "mariadb",
        "-NBe",
        "SELECT COUNT(*) FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql',"
        "'performance_schema','sys')",
    )
    n = int(q.stdout.strip() or 0) if q.returncode == 0 else 0
    checks.add(
        group,
        f"mariadb restore {src.name}",
        n > 0,
        f"{n} table(s) after restore into {img}",
    )


def drill_sqlite(src, checks, group, work):
    mat = materialize(src, work)
    if read_head(mat, 16).startswith(b"SQLite format 3"):
        target = mat
    else:  # .dump text -> rebuild
        target = work / (mat.stem + ".rebuilt.db")
        text = mat.read_text(errors="replace")
        try:
            con = sqlite3.connect(target)
            try:
                con.executescript(text)
            finally:
                con.close()
        except Exception as e:
            checks.add(
                group,
                f"sqlite restore {src.name}",
                False,
                f"rebuild from .dump failed: {type(e).__name__}: {e}",
            )
            return
    try:
        con = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
        try:
            ic = con.execute("PRAGMA integrity_check").fetchone()[0]
            n = con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        finally:
            con.close()
    except Exception as e:
        checks.add(
            group, f"sqlite restore {src.name}", False, f"{type(e).__name__}: {e}"
        )
        return
    checks.add(
        group,
        f"sqlite restore {src.name}",
        ic == "ok" and n > 0,
        f"integrity={ic}, tables={n}",
    )


def run_drill(client, backup, cfg, checks, keep_workdir=False):
    ts = backup.name
    work = DRILL_DIR / f"{client}-{ts}"
    work.mkdir(parents=True, exist_ok=True)
    containers = []
    try:
        checks.add("drill", "workdir", True, str(work))
        drill_flat(backup, cfg, checks, "drill", work)

        pg = expand(backup, dump_patterns(cfg, "postgres"))
        if pg:
            pg, _ = latest_per_prefix(pg, "drill", "postgres")
            for f in pg:
                drill_postgres(
                    f,
                    cfg,
                    checks,
                    "drill",
                    work,
                    f"ubverify-drill-pg-{uuid.uuid4().hex[:10]}",
                    containers,
                )

        my = expand(backup, dump_patterns(cfg, "mariadb"))
        if my:
            my, _ = latest_per_prefix(my, "drill", "mariadb")
            for f in my:
                drill_mariadb(
                    f,
                    cfg,
                    checks,
                    "drill",
                    work,
                    f"ubverify-drill-my-{uuid.uuid4().hex[:10]}",
                    containers,
                )

        sq = expand(backup, dump_patterns(cfg, "sqlite"))
        if sq:
            sq, _ = latest_per_prefix(sq, "drill", "sqlite")
            for f in sq:
                drill_sqlite(f, checks, "drill", work)
    finally:
        for c in containers:
            docker("rm", "-f", c)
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


def cmd_verify(args):
    manifest = load_manifest(args.manifest)
    srv = open_server() if args.required_from_server else None
    failures = 0
    for client in clients_from_args(args):
        cfg = host_cfg(manifest, client)
        backup = pick_backup(client, args.pick, args.min_age)
        checks = Checks()
        if backup is None:
            checks.add(
                "structure", "backup present", False, f"no backup found for {client}"
            )
        else:
            checks.add("structure", "backup selected", True, str(backup))
            if args.required_from_server:
                apply_server_required(cfg, client, backup, srv)
            verify_backup(backup, cfg, checks)
        jp = REPORT_DIR / f"verify-{client}.xml"
        checks.junit(jp, suite=f"ubverify.{client}")
        if checks.failures():
            failures += 1
            ntfy(
                f"Backup verification FAILED: {client}",
                f"Backup: {backup}\n"
                + "\n".join(
                    f"{c['group']}/{c['name']}: {c['detail']}"
                    for c in checks.failures()
                ),
                priority="high",
                tags="rotating_light",
            )
        else:
            ntfy(
                f"Backup verified: {client}",
                f"Backup: {backup}\n{len(checks.items)} checks passed",
                priority="low",
                tags="white_check_mark",
            )
    log(f"done: {failures} client(s) with failures")
    return 1 if failures else 0


def cmd_drill(args):
    manifest = load_manifest(args.manifest)
    failures = 0
    for client in clients_from_args(args):
        cfg = host_cfg(manifest, client)
        backup = pick_backup(client, args.pick)
        checks = Checks()
        if backup is None:
            checks.add(
                "drill", "backup present", False, f"no backup found for {client}"
            )
        else:
            checks.add("drill", "backup selected", True, str(backup))
            run_drill(client, backup, cfg, checks, args.keep_workdir)
        jp = REPORT_DIR / f"drill-{client}.xml"
        checks.junit(jp, suite=f"ubverify.drill.{client}")
        if checks.failures():
            failures += 1
            ntfy(
                f"Restore drill FAILED: {client}",
                f"Backup: {backup}\n"
                + "\n".join(f"{c['name']}: {c['detail']}" for c in checks.failures()),
                priority="high",
                tags="rotating_light",
            )
        else:
            ntfy(
                f"Restore drill OK: {client}",
                f"Backup: {backup}\n{len(checks.items)} steps passed",
                priority="low",
                tags="white_check_mark",
            )
    log(f"done: {failures} client(s) with drill failures")
    return 1 if failures else 0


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
        action="store_true",
        help="derive `required` globs from the client's server-side "
        "'Default directories to backup' setting",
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
