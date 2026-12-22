#!/usr/bin/env python3
"""ubverify.py - validate UrBackup backup contents and run restore drills.

Reads a backup tree (/backups/<client>/<YYMMDD-HHMMSS>/...) directly and
compares it with the expectations in the manifest.

Usage:
  ubverify.py verify [--client NAME] [--manifest PATH] [--pick latest|oldest]
                     [--min-age MIN] [--junit PATH] [--no-notify]
  ubverify.py drill  [--client NAME] [--manifest PATH] [--pick latest|oldest]
                     [--keep-workdir] [--junit PATH] [--no-notify]
  ubverify.py print-config [--client NAME] [--manifest PATH]

--manifest accepts either one JSON file (with optional "defaults" and
"hosts" sections) or a directory of per-host JSON files:
    <dir>/defaults.json     optional shared defaults
    <dir>/<client>.json     full or partial override for that client

The manifest format is documented in docs/manifest.md. Validation is
strict: unknown keys, wrong types, non-array list fields and non-relative
glob patterns are all rejected with a message. Manifest errors are fatal:
they are printed as "manifest error: ..." and the process exits with
status 2 (1 = one or more checks failed, 0 = all passed).

Client discovery skips hidden directories and the UrBackup server's own
storage-internal directories (see IGNORE_CLIENT_DIRS). Without --client
every remaining client directory under BACKUP_ROOT is processed.

Gzip support is content-based: any file whose first two bytes are the gzip
magic (1f 8b) is transparently decompressed for every check and for the
drill, regardless of its file name or extension. This covers dumps produced
as `pg_dumpall | gzip > name.psql.gz` as well as archives that keep the
uncompressed extension.
"""

import argparse
import configparser
import crossplane
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import yaml
from pathlib import Path

BACKUP_ROOT = Path(os.environ.get("BACKUP_ROOT", "/backups"))
MANIFEST = os.environ.get("MANIFEST", "/opt/ubverify/manifest.json")
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))
DRILL_DIR = Path(os.environ.get("DRILL_DIR", "/drill"))
REPORT_DIR = Path(os.environ.get("REPORT_DIR", "/reports"))
MIN_AGE_MIN = int(os.environ.get("MIN_AGE_MIN", "10"))
STRICT_CONF = {".json", ".toml", ".ini", ".cfg", ".yaml", ".yml", ".xml", ".conf"}
DRILL_MAX_AGE_DAYS = int(os.environ.get("DRILL_MAX_AGE_DAYS", "35"))
GZIP_MAGIC = b"\x1f\x8b"

# Directories UrBackup's server keeps inside the backup storage that are
# not client backups:
#   urbackup            server metadata (statistics, settings database)
#   urbackup_tmp_files  staging area for in-progress operations
#   clients             symlinks to each client's most recent backup
# Extend with IGNORE_CLIENT_DIRS (comma-separated) if your setup adds more.
IGNORE_CLIENT_DIRS = {"urbackup", "urbackup_tmp_files", "clients"}
IGNORE_CLIENT_DIRS |= {
    d.strip() for d in os.environ.get("IGNORE_CLIENT_DIRS", "").split(",") if d.strip()
}

LIST_FIELDS = ("required", "flat_files", "configs")
SECTION_KEYS = {"max_age_days", "required", "flat_files", "configs", "dumps", "images"}
DUMP_KINDS = ("postgres", "mariadb", "sqlite")
IMAGE_KEYS = ("postgres", "mariadb")

DUMP_EXTS = (".gz", ".psql", ".sql", ".sqlite", ".dump", ".bak", ".txt")

# Default timestamp pattern for UrBackup directories, matches YYMMDD-HHMM (e.g. 261221-1459)
DEFAULT_TS_RE = r"^\d{6}-\d{4}$"
# Default timestamp pattern for sql dump filenames. Must define named groups 'prefix' and 'ts'. Default matches YYYY-MM-DDTHH:MM:SS+SS:SS (e.g. 2026-12-21T19:59:55+00:00)
DEFAULT_DUMP_TS_RE = (
    r"^(?P<prefix>.+?)\.(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^.]+)$"
)


def _compile_pattern(raw, env_name, required_groups=()):
    try:
        rx = re.compile(raw)
    except re.error as e:
        raise SystemExit(f"{env_name} is not a valid regex: {e}")
    missing = [g for g in required_groups if g not in rx.groupindex]
    if missing:
        raise SystemExit(
            f"{env_name} must define named group(s) {missing}; got {raw!r}"
        )
    return rx


TS_RE = _compile_pattern(
    os.environ.get("BACKUP_TS_PATTERN", DEFAULT_TS_RE), "BACKUP_TS_PATTERN"
)
DUMP_TS_RE = _compile_pattern(
    os.environ.get("DUMP_TS_PATTERN", DEFAULT_DUMP_TS_RE),
    "DUMP_TS_PATTERN",
    required_groups=("prefix", "ts"),
)


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


def ntfy(title, body, priority="default", tags=""):
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic or priority == "skip":
        return
    base = os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(
        f"{base}/{topic}",
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Title": title,
            "Priority": priority,
            "Tags": tags,
            "Content-Type": "text/plain; charset=utf-8",
        },
    )
    tok = os.environ.get("NTFY_TOKEN", "")
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:
        log(f"ntfy publish failed: {e}")


# ------------------------------------------------------------------ checks


class Checks:
    def __init__(self):
        self.items = []

    def add(self, group, name, ok, detail="", warn=False):
        status = "pass" if ok else ("warn" if warn else "fail")
        self.items.append(
            {"group": group, "name": name, "status": status, "detail": str(detail)}
        )
        log(f"{status.upper():4} [{group}] {name}: {detail}")
        return ok

    def failures(self):
        return [c for c in self.items if c["status"] == "fail"]

    def junit(self, path, suite="ubverify"):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        root = ET.Element(
            "testsuite",
            {
                "name": suite,
                "tests": str(len(self.items)),
                "failures": str(len(self.failures())),
                "errors": "0",
                "skipped": "0",
            },
        )
        for c in self.items:
            tc = ET.SubElement(
                root,
                "testcase",
                {"classname": f"{suite}.{c['group']}", "name": c["name"]},
            )
            if c["status"] == "fail":
                f = ET.SubElement(tc, "failure", {"message": c["detail"][:300]})
                f.text = c["detail"]
            else:
                ET.SubElement(tc, "system-out").text = (
                    "WARN: " if c["status"] == "warn" else ""
                ) + c["detail"]
        ET.ElementTree(root).write(str(p), encoding="utf-8", xml_declaration=True)


# ------------------------------------------------------------------ backup discovery


def is_client_dir(p):
    """True for real client backup directories under BACKUP_ROOT."""
    if p.name.startswith(".") or p.name in IGNORE_CLIENT_DIRS:
        return False
    if not p.is_dir():
        return False
    # Symlinked dirs (e.g. entries under clients/) are never client roots.
    return not p.is_symlink()


def discover_clients():
    return sorted(p.name for p in BACKUP_ROOT.iterdir() if is_client_dir(p))


def backups_for(client):
    d = BACKUP_ROOT / client
    if not d.is_dir():
        return []
    return sorted(
        (p for p in d.iterdir() if p.is_dir() and TS_RE.match(p.name)),
        key=lambda p: p.name,
    )


def _dir_mtime(d):
    """Newest mtime of the backup dir and its immediate children."""
    m = d.stat().st_mtime
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    m = max(m, e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
    except OSError:
        pass
    return m


def pick_backup(client, mode="latest", min_age_min=MIN_AGE_MIN):
    bl = backups_for(client)
    if not bl:
        return None
    if mode == "oldest":
        return bl[0]
    limit = min_age_min * 60
    settled = [b for b in bl if time.time() - _dir_mtime(b) >= limit]
    return (settled or bl)[-1]


# ------------------------------------------------------------ manifest validation


class ConfigError(Exception):
    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def deep_merge(base, over):
    """Recursively merge dicts; lists and scalars in `over` replace `base`."""
    out = dict(base or {})
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def v_pattern(p, where, errors):
    if not isinstance(p, str) or not p.strip():
        errors.append(f"{where}: must be a non-empty string")
        return
    if p != p.strip():
        errors.append(f"{where}: {p!r} has leading or trailing whitespace")
    if "\\" in p:
        errors.append(f"{where}: {p!r} contains a backslash; use '/' as the separator")
        return
    if p.startswith("/"):
        errors.append(
            f"{where}: {p!r} must be relative to the backup directory; "
            f"remove the leading '/'"
        )
    elif re.match(r"^[A-Za-z]:", p):
        errors.append(
            f"{where}: {p!r} looks like a Windows path; patterns are "
            f"relative to the backup directory"
        )
    if ".." in p.split("/"):
        errors.append(f"{where}: {p!r} must not contain '..'")
    if p == "**":
        errors.append(
            f"{where}: '**' matches directories only, never files; use '**/*'"
        )
    elif p.endswith("/**"):
        errors.append(
            f"{where}: {p!r} ends with '/**', which matches directories "
            f"only, never files; use '{p}/*'"
        )


def v_pattern_list(v, where, errors):
    if not isinstance(v, list):
        errors.append(
            f"{where}: must be a JSON array of glob strings, got "
            f"{type(v).__name__}; use [] to disable"
        )
        return
    for i, p in enumerate(v):
        v_pattern(p, f"{where}[{i}]", errors)


def validate_section(obj, where, errors):
    if not isinstance(obj, dict):
        errors.append(f"{where}: must be a JSON object")
        return
    for k in obj:
        if k not in SECTION_KEYS:
            errors.append(
                f"{where}.{k}: unknown key (allowed: {', '.join(sorted(SECTION_KEYS))})"
            )
    for key in LIST_FIELDS:
        if key in obj:
            v_pattern_list(obj[key], f"{where}.{key}", errors)
    if "max_age_days" in obj:
        v = obj["max_age_days"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            errors.append(f"{where}.max_age_days: must be a positive number")
    if "dumps" in obj:
        d = obj["dumps"]
        if not isinstance(d, dict):
            errors.append(
                f"{where}.dumps: must be a JSON object mapping "
                f"{' / '.join(DUMP_KINDS)} to arrays"
            )
        else:
            for k, v in d.items():
                if k not in DUMP_KINDS:
                    errors.append(
                        f"{where}.dumps.{k}: unknown dump kind "
                        f"(supported: {', '.join(DUMP_KINDS)})"
                    )
                else:
                    v_pattern_list(v, f"{where}.dumps.{k}", errors)
    if "images" in obj:
        im = obj["images"]
        if not isinstance(im, dict):
            errors.append(f"{where}.images: must be a JSON object")
        else:
            for k, v in im.items():
                if k not in IMAGE_KEYS:
                    errors.append(
                        f"{where}.images.{k}: unknown key "
                        f"(supported: {', '.join(IMAGE_KEYS)})"
                    )
                elif not isinstance(v, str) or not v.strip():
                    errors.append(
                        f"{where}.images.{k}: must be a non-empty "
                        f"image reference string"
                    )


def read_json(p, where, errors):
    try:
        return json.loads(Path(p).read_text())
    except OSError as e:
        errors.append(f"{where}: cannot read: {e}")
    except json.JSONDecodeError as e:
        errors.append(f"{where}: invalid JSON: {e}")
    return None


def load_manifest(path):
    """Return (defaults, hosts_map, dir_path); raises ConfigError."""
    p = Path(path)
    errors = []
    if not p.exists():
        raise ConfigError([f"manifest not found: {p}"])

    if p.is_dir():
        defaults = {}
        dj = p / "defaults.json"
        if dj.is_file():
            defaults = read_json(dj, "defaults.json", errors)
            if defaults is None:
                raise ConfigError(errors)
            validate_section(defaults, "defaults.json", errors)
        if errors:
            raise ConfigError(errors)
        return defaults, {}, p

    data = read_json(p, str(p), errors)
    if data is None:
        raise ConfigError(errors)
    if not isinstance(data, dict):
        raise ConfigError([f"{p}: top level must be a JSON object"])
    for k in data:
        if k not in ("defaults", "hosts"):
            errors.append(
                f"{p}: unknown top-level key {k!r} (allowed: defaults, hosts)"
            )
    defaults = data.get("defaults", {})
    validate_section(defaults, "defaults", errors)
    hosts = data.get("hosts", {})
    if not isinstance(hosts, dict):
        errors.append("hosts: must be a JSON object mapping client name to a section")
        hosts = {}
    else:
        for client, sec in hosts.items():
            validate_section(sec, f"hosts.{client}", errors)
    if errors:
        raise ConfigError(errors)
    return defaults, hosts, None


def effective_cfg(defaults, hosts_map, dir_path, client):
    """Merge defaults with the client's overrides; raises ConfigError."""
    if dir_path is not None:
        cfg = dict(defaults)
        for name in (f"{client}.json", f"{client.lower()}.json"):
            hf = dir_path / name
            if hf.is_file():
                errors = []
                sec = read_json(hf, name, errors)
                if sec is None:
                    raise ConfigError(errors)
                validate_section(sec, name, errors)
                if errors:
                    raise ConfigError(errors)
                cfg = deep_merge(cfg, sec)
                break
        return cfg
    return deep_merge(defaults, hosts_map.get(client, {}))


def dump_globs(cfg, kind):
    return list((cfg.get("dumps") or {}).get(kind) or [])


# ------------------------------------------------------------ file helpers


def is_gzip(path):
    """True if the file starts with the gzip magic bytes, whatever its name."""
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == GZIP_MAGIC
    except OSError:
        return False


def open_maybe_gz(path):
    return gzip.open(path, "rb") if is_gzip(path) else open(path, "rb")


def expand(root, patterns):
    seen, out = set(), []
    for pat in patterns:
        try:
            hits = list(root.glob(pat))
        except (ValueError, NotImplementedError, OSError) as e:
            log(f"glob error for {pat!r}: {e}")
            continue
        for p in sorted(hits):
            if p.is_file() and p not in seen:
                seen.add(p)
                out.append(p)
    return sorted(out)


def read_head(path, n=8192):
    try:
        with open_maybe_gz(path) as fh:
            return fh.read(n)
    except (OSError, EOFError):
        return b""


def read_tail(path, n=4096):
    try:
        buf = b""
        with open_maybe_gz(path) as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                buf = (buf + chunk)[-n:]
        return buf
    except (OSError, EOFError):
        return b""


def scan_for(path, needles, limit=64 * 2**20):
    found, tail, total = set(), b"", 0
    try:
        with open_maybe_gz(path) as fh:
            while total < limit and len(found) < len(needles):
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                buf = tail + chunk
                for n in needles:
                    if n in buf:
                        found.add(n)
                tail, total = buf[-64:], total + len(chunk)
    except (OSError, EOFError):
        pass
    return found


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def materialize(src, dst):
    """Copy src to dst, decompressing when the content is gzip (by magic).

    Returns the actual path written: a `.gz` suffix is dropped when the
    content was decompressed; an uncompressed copy keeps the name.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if is_gzip(src):
        if dst.suffix == ".gz":
            dst = dst.with_suffix("")
        with gzip.open(src, "rb") as fi, open(dst, "wb") as fo:
            shutil.copyfileobj(fi, fo)
    else:
        shutil.copy2(src, dst)
    return dst


# ------------------------------------------- latest dump per database


def dump_name_parts(path):
    """('docmost-db', '2026-12-21T19:59:55+00:00') from
    'docmost-db.2026-12-21T19:59:55+00:00.psql.gz'. Unparseable -> (name, '')."""
    name, low, stripped = path.name, path.name.lower(), True
    while stripped:
        stripped = False
        for ext in DUMP_EXTS:
            if low.endswith(ext):
                name, low, stripped = name[: -len(ext)], low[: -len(ext)], True
                break
    m = DUMP_TS_RE.match(name)
    if m:
        return m.group("prefix"), m.group("ts")
    return name, ""


def latest_per_prefix(files, group, kind):
    """Keep the newest file per database; return (latest, skipped)."""
    groups = {}
    for f in files:
        prefix, ts = dump_name_parts(f)
        groups.setdefault(prefix, []).append((ts, f.stat().st_mtime, f))
    latest, skipped = [], []
    for prefix in sorted(groups):
        ordered = [
            f
            for _, _, f in sorted(groups[prefix], key=lambda t: (t[0], t[1], t[2].name))
        ]
        latest.append(ordered[-1])
        skipped.extend(ordered[:-1])
    if skipped:
        log(
            f"[{group}] {kind}: checking latest dump per database, skipping "
            f"{len(skipped)} older dump(s): "
            + ", ".join(p.name for p in skipped[:5])
            + (" ..." if len(skipped) > 5 else "")
        )
    return latest, skipped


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
        elif ext == ".conf":
            if crossplane.parse(text)["status"] == "failed":
                raise SyntaxError("Invalid nginx config syntax")
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


# ---------------------------------------------------------- content checks


def check_required(root, patterns, checks, group):
    if not patterns:
        log("[structure] required not configured; skipping")
        return
    for pat in patterns:
        n = len(expand(root, [pat]))
        checks.add(group, f"required {pat}", n > 0, f"{n} file(s)")


def check_flat(root, patterns, checks, group, max_age_days=None):
    if not patterns:
        log("[files] flat_files not configured; skipping")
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
        log("[configs] configs not configured; skipping")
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


def check_postgres(files, checks, group):
    if not files:
        log(f"[{group}] postgres dumps not configured or empty; skipping")
        return
    files, _ = latest_per_prefix(files, group, "postgres")
    for f in files:
        if read_head(f, 5) == b"PGDMP":  # custom format
            r = subprocess.run(
                ["pg_restore", "--list", str(f)], capture_output=True, text=True
            )
            if r.returncode != 0:
                checks.add(
                    group,
                    f"postgres {f.name}",
                    False,
                    r.stderr.strip()[:300] or "pg_restore -l failed",
                )
                continue
            tables = sum(
                1 for ln in r.stdout.splitlines() if re.match(r"^\d+;.*\sTABLE\s", ln)
            )
            checks.add(
                group,
                f"postgres {f.name}",
                tables > 0,
                f"custom format, {tables} table(s) in TOC",
            )
        else:  # plain SQL
            found = scan_for(f, [b"CREATE TABLE"])
            checks.add(
                group,
                f"postgres {f.name} (plain SQL)",
                b"CREATE TABLE" in found,
                "CREATE TABLE present"
                if b"CREATE TABLE" in found
                else "no CREATE TABLE in first 64 MiB",
            )


def check_mariadb(files, checks, group):
    if not files:
        log(f"[{group}] mariadb dumps not configured or empty; skipping")
        return
    files, _ = latest_per_prefix(files, group, "mariadb")
    for f in files:
        head = read_head(f, 8192)
        tail = read_tail(f)
        has_hdr = b"MariaDB dump" in head or b"MySQL dump" in head
        has_tbl = b"CREATE TABLE" in scan_for(f, [b"CREATE TABLE"])
        has_end = b"Dump completed" in tail
        checks.add(
            group,
            f"mariadb {f.name}",
            has_hdr and has_tbl and has_end,
            f"header={has_hdr} tables={has_tbl} trailer={has_end}",
        )


def check_sqlite(files, checks, group):
    if not files:
        log(f"[{group}] sqlite dumps not configured or empty; skipping")
        return
    files, _ = latest_per_prefix(files, group, "sqlite")
    for f in files:
        if read_head(f, 16).startswith(b"SQLite format 3"):
            try:
                con = sqlite3.connect(f"file:{f}?mode=ro", uri=True)
                try:
                    ic = con.execute("PRAGMA integrity_check").fetchone()[0]
                    n = con.execute(
                        "SELECT count(*) FROM sqlite_master WHERE type='table'"
                    ).fetchone()[0]
                finally:
                    con.close()
            except Exception as e:
                checks.add(group, f"sqlite {f.name}", False, f"{type(e).__name__}: {e}")
                continue
            checks.add(
                group,
                f"sqlite {f.name}",
                ic == "ok" and n > 0,
                f"integrity={ic}, tables={n}",
            )
        else:  # .dump text
            found = scan_for(f, [b"CREATE TABLE"])
            checks.add(
                group,
                f"sqlite sql {f.name}",
                b"CREATE TABLE" in found,
                "SQL text dump with CREATE TABLE"
                if b"CREATE TABLE" in found
                else "no CREATE TABLE in first 64 MiB",
            )


# ------------------------------------------------------------ restore drill


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True)


def wait_until(fn, timeout=150, interval=2):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(interval)
    return False


def drill_files(root, cfg, checks, group, work):
    patterns = list(cfg.get("flat_files") or []) + list(cfg.get("configs") or [])
    if not patterns:
        log("[drill] flat_files and configs not configured; skipping file restore")
        return
    dst_root = work / "restored"
    copied, mismatched = 0, []
    for pat in patterns:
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
        f"{copied} file(s) copied to {dst_root}"
        + (f"; checksum mismatches: {mismatched[:5]}" if mismatched else ""),
    )
    restored_cfgs = expand(dst_root, list(cfg.get("configs") or []))
    if restored_cfgs:
        bad = []
        for f in restored_cfgs:
            if f.suffix.lower() in STRICT_CONF:
                err = parse_config(f)
                if err:
                    bad.append(f"{f.relative_to(dst_root)}: {err}")
        checks.add(
            group,
            "restored configs parse",
            not bad,
            "ok" if not bad else "; ".join(bad[:5]),
        )


def drill_postgres(files, cfg, checks, group, work):
    if not files:
        return
    image = (cfg.get("images") or {}).get("postgres", "postgres:17")
    for f in files:
        name = "ubv-pg-" + uuid.uuid4().hex[:8]
        try:
            r = docker(
                "run",
                "-d",
                "--rm",
                "--name",
                name,
                "-e",
                "POSTGRES_PASSWORD=drill",
                "-e",
                "POSTGRES_DB=drill",
                image,
            )
            if r.returncode != 0:
                checks.add(
                    group,
                    f"pg drill {f.name}",
                    False,
                    "container start failed: " + r.stderr.strip()[:200],
                )
                continue
            if not wait_until(
                lambda: (
                    docker(
                        "exec", name, "pg_isready", "-U", "postgres", "-d", "drill"
                    ).returncode
                    == 0
                )
            ):
                checks.add(
                    group,
                    f"pg drill {f.name}",
                    False,
                    "postgres did not become ready in 150s",
                )
                continue
            src = materialize(f, work / ("pg-" + f.name))
            docker("cp", str(src), f"{name}:/tmp/dump")
            if read_head(src, 5) == b"PGDMP":
                cmd = [
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    "drill",
                    "--no-owner",
                    "--exit-on-error",
                    "/tmp/dump",
                ]
            else:
                cmd = [
                    "psql",
                    "-U",
                    "postgres",
                    "-d",
                    "drill",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-q",
                    "-f",
                    "/tmp/dump",
                ]
            r = docker("exec", name, *cmd)
            if r.returncode != 0:
                checks.add(
                    group,
                    f"pg drill {f.name}",
                    False,
                    "restore failed: " + (r.stderr or r.stdout).strip()[:300],
                )
                continue
            q = docker(
                "exec",
                name,
                "psql",
                "-U",
                "postgres",
                "-d",
                "drill",
                "-tAc",
                "select count(*) from information_schema.tables "
                "where table_schema not in ('pg_catalog','information_schema')",
            )
            n = int(q.stdout.strip() or 0)
            checks.add(
                group,
                f"pg drill {f.name}",
                n > 0,
                f"restored into {image}, {n} table(s)",
            )
        except Exception as e:
            checks.add(group, f"pg drill {f.name}", False, f"{type(e).__name__}: {e}")
        finally:
            docker("rm", "-f", name)


def drill_mariadb(files, cfg, checks, group, work):
    if not files:
        return
    image = (cfg.get("images") or {}).get("mariadb", "mariadb:11")
    for f in files:
        name = "ubv-ma-" + uuid.uuid4().hex[:8]
        try:
            r = docker(
                "run",
                "-d",
                "--rm",
                "--name",
                name,
                "-e",
                "MARIADB_ROOT_PASSWORD=drill",
                "-e",
                "MARIADB_DATABASE=drill",
                image,
            )
            if r.returncode != 0:
                checks.add(
                    group,
                    f"mariadb drill {f.name}",
                    False,
                    "container start failed: " + r.stderr.strip()[:200],
                )
                continue
            if not wait_until(
                lambda: (
                    docker(
                        "exec",
                        name,
                        "mariadb-admin",
                        "ping",
                        "-uroot",
                        "-pdrill",
                        "--silent",
                    ).returncode
                    == 0
                )
            ):
                checks.add(
                    group,
                    f"mariadb drill {f.name}",
                    False,
                    "mariadb did not become ready in 150s",
                )
                continue
            src = materialize(f, work / ("ma-" + f.name))
            docker("cp", str(src), f"{name}:/tmp/dump.sql")
            r = docker(
                "exec", name, "sh", "-c", "mariadb -uroot -pdrill drill < /tmp/dump.sql"
            )
            if r.returncode != 0:
                checks.add(
                    group,
                    f"mariadb drill {f.name}",
                    False,
                    "restore failed: " + (r.stderr or r.stdout).strip()[:300],
                )
                continue
            q = docker(
                "exec",
                name,
                "mariadb",
                "-uroot",
                "-pdrill",
                "-N",
                "-B",
                "-e",
                "select count(*) from information_schema.tables "
                "where table_schema='drill'",
            )
            n = int(q.stdout.strip() or 0)
            checks.add(
                group,
                f"mariadb drill {f.name}",
                n > 0,
                f"restored into {image}, {n} table(s)",
            )
        except Exception as e:
            checks.add(
                group, f"mariadb drill {f.name}", False, f"{type(e).__name__}: {e}"
            )
        finally:
            docker("rm", "-f", name)


def drill_sqlite(files, checks, group, work):
    for f in files:
        try:
            dst = materialize(f, work / ("sq-" + f.name))
            if read_head(dst, 16).startswith(b"SQLite format 3"):
                db = dst
            else:
                db = work / ("fromsql-" + dst.stem)
                con = sqlite3.connect(db)
                try:
                    con.executescript(dst.read_text(errors="replace"))
                    con.commit()
                finally:
                    con.close()
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                ic = con.execute("PRAGMA integrity_check").fetchone()[0]
                tables = [
                    r[0]
                    for r in con.execute(
                        "select name from sqlite_master where type='table' "
                        "and name not like 'sqlite_%'"
                    )
                ]
                sample = None
                if tables:
                    try:
                        sample = con.execute(
                            f'select count(*) from "{tables[0]}"'
                        ).fetchone()[0]
                    except Exception:
                        pass
            finally:
                con.close()
            checks.add(
                group,
                f"sqlite drill {f.name}",
                ic == "ok" and bool(tables),
                f"integrity={ic}, {len(tables)} table(s), "
                f"rows in {tables[0] if tables else '-'}={sample}",
            )
        except Exception as e:
            checks.add(
                group, f"sqlite drill {f.name}", False, f"{type(e).__name__}: {e}"
            )


def record_drill(client, backup, ok):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "last_drill.json").write_text(
            json.dumps(
                {"time": int(time.time()), "client": client, "backup": backup, "ok": ok}
            )
        )
    except OSError as e:
        log(f"could not record drill state: {e}")


# ------------------------------------------------------------ orchestration


def verify_backup(root, cfg, checks):
    checks.add("structure", "backup selected", root.is_dir(), str(root))
    check_required(root, list(cfg.get("required") or []), checks, "structure")
    check_flat(
        root,
        list(cfg.get("flat_files") or []),
        checks,
        "files",
        cfg.get("max_age_days"),
    )
    check_configs(root, list(cfg.get("configs") or []), checks, "configs")
    pg_globs, ma_globs, sq_globs = (
        dump_globs(cfg, "postgres"),
        dump_globs(cfg, "mariadb"),
        dump_globs(cfg, "sqlite"),
    )
    if pg_globs:
        check_postgres(expand(root, pg_globs), checks, "dumps")
    else:
        log("[dumps] postgres not configured; skipping")
    if ma_globs:
        check_mariadb(expand(root, ma_globs), checks, "dumps")
    else:
        log("[dumps] mariadb not configured; skipping")
    if sq_globs:
        check_sqlite(expand(root, sq_globs), checks, "dumps")
    else:
        log("[dumps] sqlite not configured; skipping")


def run_drill(client, root, cfg, checks, keep):
    if not shutil.which("docker"):
        checks.add(
            "drill",
            "docker available",
            False,
            "docker CLI not found; mount /var/run/docker.sock and install the docker CLI",
        )
        record_drill(client, root.name, False)
        return
    work = DRILL_DIR / f"{client}-{root.name}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        drill_files(root, cfg, checks, "drill", work)
        if dump_globs(cfg, "postgres"):
            drill_postgres(
                expand(root, dump_globs(cfg, "postgres")), cfg, checks, "drill", work
            )
        if dump_globs(cfg, "mariadb"):
            drill_mariadb(
                expand(root, dump_globs(cfg, "mariadb")), cfg, checks, "drill", work
            )
        if dump_globs(cfg, "sqlite"):
            drill_sqlite(expand(root, dump_globs(cfg, "sqlite")), checks, "drill", work)
    finally:
        if keep:
            log(f"kept drill workdir {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    record_drill(client, root.name, not checks.failures())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", nargs="?", choices=["verify", "drill", "print-config"])
    ap.add_argument("--client")
    ap.add_argument(
        "--manifest",
        help="manifest JSON file or directory of "
        "<client>.json files (default: $MANIFEST)",
    )
    ap.add_argument("--pick", choices=["latest", "oldest"], default="latest")
    ap.add_argument("--min-age", type=int, default=MIN_AGE_MIN)
    ap.add_argument("--junit")
    ap.add_argument("--keep-workdir", action="store_true")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args()
    if not args.action:
        ap.error("an action is required (verify, drill or print-config)")

    mpath = args.manifest or MANIFEST
    try:
        defaults, hosts_map, dir_path = load_manifest(mpath)
    except ConfigError as e:
        for msg in e.errors:
            log(f"manifest error: {msg}")
        return 2

    clients = [args.client] if args.client else discover_clients()
    if not clients:
        log(f"no client directories under {BACKUP_ROOT}")
        return 1

    if args.action == "print-config":
        for client in clients:
            try:
                cfg = effective_cfg(defaults, hosts_map, dir_path, client)
            except ConfigError as e:
                for msg in e.errors:
                    log(f"manifest error: {msg}")
                return 2
            print(json.dumps({client: cfg}, indent=2))
        return 0

    rc = 0
    for client in clients:
        try:
            cfg = effective_cfg(defaults, hosts_map, dir_path, client)
        except ConfigError as e:
            for msg in e.errors:
                log(f"manifest error: {msg}")
            return 2

        try:
            root = pick_backup(client, args.pick, args.min_age)
            checks = Checks()
            if root is None:
                checks.add(
                    "structure",
                    "backup present",
                    False,
                    f"no backup directories for {client} under {BACKUP_ROOT}",
                )
            else:
                verify_backup(root, cfg, checks)
                if args.action == "drill":
                    run_drill(client, root, cfg, checks, args.keep_workdir)

            junit_path = (
                args.junit
                if (args.junit and len(clients) == 1)
                else str(REPORT_DIR / f"junit-{args.action}-{client}.xml")
            )
            checks.junit(junit_path, suite=f"ubverify.{args.action}")

            fails = checks.failures()
            log(
                f"{args.action} {client}: {len(checks.items)} check(s), "
                f"{len(fails)} failure(s), report {junit_path}"
            )
            if fails:
                rc = 1
                if not args.no_notify:
                    lines = [
                        f"{c['group']}/{c['name']}: {c['detail']}" for c in fails[:8]
                    ]
                    ntfy(
                        f"Backup {args.action} failed: {client}",
                        "\n".join(lines),
                        "high",
                        "warning",
                    )
        except Exception as e:
            log(f"fatal while processing {client}: {type(e).__name__}: {e}")
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
