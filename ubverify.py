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
import hashlib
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
from collections.abc import Callable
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
    UrBackup,
    backup_time,
    cfg_patterns,
    contains,
    derive_required,
    discover_clients,
    dump_databases,
    dump_name_parts,
    dump_patterns,
    dump_time,
    expand,
    host_cfg,
    latest_per_prefix,
    load_manifest,
    log,
    materialize,
    ntfy,
    pick_backup,
    plain_file,
    read_head,
    read_tail,
)

# Limit between a backup and its newest dump when dump_max_age_days is unset.
DEFAULT_DUMP_MAX_AGE_DAYS = 2

# Images for the restore drill when the manifest does not name one.
DEFAULT_IMAGES = {"postgres": "postgres:17", "mariadb": "mariadb:11"}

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


def error_text(result, fallback):
    """The error output of a finished command, shortened for reports."""
    return result.stderr.strip()[:300] or fallback


def attempt(check, *args):
    """Call a check that returns (ok, detail); an exception is a failure."""
    try:
        return check(*args)
    except DrillError as e:
        return False, str(e)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# ========================================================== content checks


def parse_ini(text):
    """Parse INI text; raises when it is invalid."""
    configparser.ConfigParser(interpolation=None, strict=False).read_string(text)


def parse_yaml(text):
    """Parse every document in YAML text; raises when it is invalid."""
    list(yaml.safe_load_all(text))


# file extension -> function that raises when the text is invalid
TEXT_PARSERS: dict[str, Callable[[str], object]] = {
    ".json": json.loads,
    ".toml": tomllib.loads,
    ".ini": parse_ini,
    ".cfg": parse_ini,
    ".yaml": parse_yaml,
    ".yml": parse_yaml,
    ".xml": ET.fromstring,
}


def parse_config(f):
    """Parse a config file by extension; return an error or None. Files with
    other extensions are not parsed."""
    parse = TEXT_PARSERS.get(f.suffix.lower())
    if parse is None:
        return None
    try:
        raw = f.read_bytes()
        if b"\x00" in raw[:4096]:
            return "looks binary (NUL byte in header)"
        parse(raw.decode("utf-8", errors="replace"))
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def check_required(root, patterns, checks, group):
    """Each `required` glob must match at least one file."""
    for pat in patterns:
        n = len(expand(root, [pat]))
        checks.add(group, f"required {pat}", n > 0, f"{n} file(s)")


def check_flat(root, patterns, checks, group, max_age_days=None):
    """`flat_files` must exist and not be empty; old files only warn."""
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
    """Config files must exist, not be empty and have valid syntax."""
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


def select_named_dumps(root, cfg, checks, group):
    """The newest dump of each database configured by name, as (kind, file,
    image), and the set of all files that belong to those databases. A database
    without a dump is a failure."""
    databases = dump_databases(cfg)
    if not databases:
        return [], set()
    path = (cfg["dumps"].get("path") or "").rstrip("/")
    by_prefix = {}
    for f in expand(root, [f"{path}/*" if path else "*"]):
        by_prefix.setdefault(dump_name_parts(f)[0], []).append(f)
    selected, claimed = [], set()
    for name, db in databases.items():
        kind, prefix = db["type"], db.get("prefix", name)
        files = by_prefix.get(prefix, [])
        claimed.update(files)
        if not files:
            checks.add(
                group,
                f"{kind} dump of {name} present",
                False,
                f"no {prefix}.<timestamp>.* in {path or 'the backup root'}; "
                f"names found: {', '.join(sorted(by_prefix)[:10]) or 'none'}",
            )
        for f in latest_per_prefix(files, group, kind):
            selected.append((kind, f, db.get("test_image") or image_for(cfg, kind)))
    return selected, claimed


def select_dumps(root, cfg, checks, group):
    """The dumps to check, as (kind, file, image): the newest one of each named
    database, then the newest per database among the other files that match the
    globs. Globs that match nothing are a failure: that is what a failed dump job
    looks like."""
    selected, claimed = select_named_dumps(root, cfg, checks, group)
    named_kinds = {kind for kind, *_ in selected}
    for kind in DUMP_CHECKS:
        patterns = dump_patterns(cfg, kind)
        if not patterns:
            if kind not in named_kinds:
                log(f"[{group}] {kind} dumps not configured; skipping")
            continue
        files = expand(root, patterns)
        if not files:
            checks.add(
                group,
                f"{kind} dumps present",
                False,
                f"no files matched {patterns}; use [] to disable",
            )
        others = [f for f in files if f not in claimed]
        image = image_for(cfg, kind)
        selected += [(kind, f, image) for f in latest_per_prefix(others, group, kind)]
    return selected


def image_for(cfg, kind):
    """The image to drill a dump kind with, unless its database names another."""
    return (cfg.get("images") or {}).get(kind) or DEFAULT_IMAGES.get(kind)


def check_dump_age(f, kind, backup, max_age_days, checks, group):
    """Fail a dump that is much older than the backup it is in."""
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
    if not contains(f, b"CREATE TABLE"):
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
    """Whether pg_dump or pg_dumpall output is complete."""
    # pg_dumpall embeds complete pg_dump outputs, so it needs its own marker
    if b"PostgreSQL database cluster dump" in head:
        return b"PostgreSQL database cluster dump complete" in tail
    return b"PostgreSQL database dump complete" in tail


def sqlite_trailer_ok(_head, tail):
    """Whether the output of sqlite3's .dump is complete."""
    return tail.rstrip().endswith(b"COMMIT;")


def check_pg_archive(f):
    """Check a custom-format dump; return (ok, detail)."""
    with plain_file(f) as path:
        toc = run_cmd(["pg_restore", "--list", str(path)])
        if toc.returncode != 0:
            return False, error_text(toc, "pg_restore --list failed")
        # the table of contents is at the start; read all data to spot truncation
        data = run_cmd(["pg_restore", "--file=/dev/null", str(path)])
        if data.returncode != 0:
            return False, error_text(data, "pg_restore failed")
    tables = sum(
        1
        for ln in toc.stdout.splitlines()
        if re.match(r"^\d+;.*\sTABLE\s(?!DATA\s)", ln)
    )
    return tables > 0, f"custom format, {tables} table(s) in TOC"


def check_postgres(f):
    """Check a Postgres dump, custom format or plain SQL."""
    if read_head(f, 5) == b"PGDMP":
        return check_pg_archive(f)
    return check_sql_text(f, postgres_trailer_ok)


def check_mariadb(f):
    """Check a MariaDB/MySQL text dump."""
    head = read_head(f)
    has_hdr = b"MariaDB dump" in head or b"MySQL dump" in head
    has_tbl = contains(f, b"CREATE TABLE")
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
            "SELECT count(*) FROM sqlite_master WHERE type='table' "
            "AND substr(name, 1, 7) <> 'sqlite_'"  # internal, such as statistics
        ).fetchone()[0]
    finally:
        con.close()
    return integrity == "ok" and tables > 0, f"integrity={integrity}, tables={tables}"


def check_sqlite(f):
    """Check a SQLite database file or text dump."""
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
    """Check the newest dump of every database."""
    max_age = cfg.get("dump_max_age_days") or DEFAULT_DUMP_MAX_AGE_DAYS
    for kind, f, _ in select_dumps(root, cfg, checks, group):
        checks.add(group, f"{kind} {f.name}", *attempt(DUMP_CHECKS[kind], f))
        check_dump_age(f, kind, root, max_age, checks, group)


def verify_backup(root, cfg, checks):
    """Run every configured check on one backup directory."""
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


def apply_server_required(cfg, client, backup, api):
    """Replace cfg['required'] with globs derived from the client's server-side
    'Default directories to backup'. The manifest's list is kept when the API is
    unavailable, the setting is empty or nothing can be derived from it."""
    entries = api.default_dirs(client) if api else []
    pats, errs = derive_required(backup, entries)
    for e in errs:
        log(f"[structure] default_dirs: {e}")
    if pats:
        cfg["required"] = pats
        log(f"[structure] required from server for {client}: {', '.join(pats)}")
        return
    if api is None:
        reason = "API unavailable"
    elif not entries:
        reason = "server default_dirs empty (client-managed?)"
    else:
        reason = "no required globs derivable from default_dirs"
    log(f"[structure] {reason}; manifest required kept for {client}")


# ========================================================= restore drill


def docker(*args, stdin=None):
    """Run a docker command; raise DrillError when it fails."""
    r = run_cmd(["docker", *args], stdin=stdin)
    if r.returncode != 0:
        raise DrillError(error_text(r, f"docker {args[0]} exited {r.returncode}"))
    return r


def wait_cmd(cmd, timeout=120):
    """Repeat a command until it succeeds; False when time runs out."""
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
        docker("run", "-d", "--rm", "--network=none", "--name", cname, "-e", env, image)
        if not wait_cmd(["docker", "exec", cname, *ready_cmd]):
            raise DrillError(f"{image} did not become ready in 120 s")
        yield cname
    finally:
        run_cmd(["docker", "rm", "-f", "-v", cname])


def sha256(path):
    """SHA-256 of a file as hex."""
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def drill_flat(root, cfg, checks, group, work):
    """Copy flat files and configs, compare checksums and parse the copies."""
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
    """Run a count query in a container and return the number."""
    return int(docker("exec", *cmd).stdout.strip() or 0)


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


def drill_postgres(src, img, work):
    """Restore a Postgres dump into a throwaway container and count tables."""
    mat = materialize(src, work)
    # The image's init phase runs a socket-only server, so wait for TCP.
    ready = ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
    with drill_container("pg", img, "POSTGRES_HOST_AUTH_METHOD=trust", ready) as cname:
        if read_head(mat, 5) == b"PGDMP":  # custom format
            docker("exec", cname, "createdb", "-U", "postgres", "ubverify_drill")
            restore = "pg_restore --no-owner --no-privileges -U postgres"
            restore += " -d ubverify_drill"
        else:  # plain SQL
            restore = "psql -q -U postgres -v ON_ERROR_STOP=0"
        with open(mat, "rb") as fh:
            r = docker("exec", "-i", cname, *restore.split(), stdin=fh)
        errors = pg_restore_errors(r.stderr)
        if errors:
            raise DrillError("\n".join(errors[:5])[:300])
        n = count_pg_tables(cname)
    return n > 0, f"{n} table(s) after restore into {img}"


def drill_mariadb(src, img, work):
    """Restore a MariaDB dump into a throwaway container and count tables."""
    mat = materialize(src, work)
    ready = ["healthcheck.sh", "--connect", "--innodb_initialized"]
    with drill_container(
        "my", img, "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD=1", ready
    ) as cname:
        with open(mat, "rb") as fh:
            docker("exec", "-i", cname, "mariadb", stdin=fh)
        n = query_count(
            cname,
            "mariadb",
            "-NBe",
            "SELECT COUNT(*) FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql',"
            "'performance_schema','sys')",
        )
    return n > 0, f"{n} table(s) after restore into {img}"


# A database analyzed by a SQLite built with STAT4 (or the older STAT3) has these
# tables. Its dump fills them but relies on ANALYZE to create them, which only works
# in such a build. Their names are reserved, hence writable_schema.
SQLITE_STAT_TABLES = """
PRAGMA writable_schema=ON;
CREATE TABLE sqlite_stat3 (tbl, idx, neq, nlt, ndlt, sample);
CREATE TABLE sqlite_stat4 (tbl, idx, neq, nlt, ndlt, sample);
PRAGMA writable_schema=OFF;
"""


def drill_sqlite(src, _img, work):
    """Rebuild or copy a SQLite database and check its integrity."""
    mat = materialize(src, work)
    if read_head(mat, 16).startswith(b"SQLite format 3"):
        return inspect_sqlite(mat)
    target = work / (mat.name + ".rebuilt.db")  # .dump text -> rebuild
    con = sqlite3.connect(target)
    try:
        con.executescript(SQLITE_STAT_TABLES)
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
    """Restore everything the manifest lists for one backup, then clean up."""
    work = DRILL_DIR / f"{client}-{backup.name}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        checks.add("drill", "workdir", True, str(work))
        drill_flat(backup, cfg, checks, "drill", work)
        for kind, f, img in select_dumps(backup, cfg, checks, "drill"):
            result = attempt(DUMP_DRILLS[kind], f, img, work)
            checks.add("drill", f"{kind} restore {f.name}", *result)
    finally:
        if keep_workdir:
            log(f"keeping workdir {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


# ================================================================== CLI


def clients_from_args(args):
    """The client given with --client, or all that have backups."""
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
                "high",
            )
        else:
            ntfy(
                f"{title} OK: {client}",
                f"Backup: {backup}\n{len(checks.items)} checks passed",
            )
    log(f"done: {failed} client(s) with {mode} failures")
    return 1 if failed else 0


def cmd_verify(args):
    """verify: check the content of each client's backup."""
    api = UrBackup.connect() if args.required_from_server else None

    def verify(client, backup, cfg, checks):
        """Verify one backup, after settling its `required` list."""
        if args.required_from_server:
            apply_server_required(cfg, client, backup, api)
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
    """drill: restore each client's backup into scratch targets."""

    def drill(client, backup, cfg, checks):
        """Drill one backup."""
        run_drill(client, backup, cfg, checks, args.keep_workdir)

    return run_clients(args, "drill", "Restore drill", args.min_age, drill)


def cmd_print_config(args):
    """print-config: show the effective manifest of each client."""
    manifest = load_manifest(args.manifest)
    api = UrBackup.connect() if args.required_from_server else None
    for client in clients_from_args(args):
        cfg = host_cfg(manifest, client)
        if args.required_from_server:
            backup = pick_backup(client, "latest", 0)
            if backup:
                apply_server_required(cfg, client, backup, api)
        print(f"# {client}")
        print(json.dumps(cfg, indent=2, sort_keys=True))
    return 0


def main(argv=None):
    """Parse the command line, run the command and return its exit status."""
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
    p = sub.add_parser("verify", help="validate latest backup contents")
    p.set_defaults(run=cmd_verify)
    p = sub.add_parser("drill", help="full restore drill into scratch targets")
    p.add_argument("--keep-workdir", action="store_true")
    p.set_defaults(run=cmd_drill)
    p = sub.add_parser("print-config", help="show effective manifest for clients")
    p.set_defaults(run=cmd_print_config)
    args = ap.parse_args(argv)

    try:
        return args.run(args)
    except ManifestError as e:
        log("manifest error:")
        log(str(e))
        return 2


if __name__ == "__main__":
    sys.exit(main())
