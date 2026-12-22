#!/usr/bin/env python3
"""ubcommon.py - shared library for ubverify.py and ubnotify.py.

Contains environment configuration, ntfy publishing, manifest loading and
validation, backup/dump discovery helpers, the Checks result model, and the
UrBackup API client used to read per-client settings.
"""

import gzip
import hashlib
import json
import os
import re
import shutil
import time
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

BASE_DIR = Path(__file__).resolve().parent  # dir containing ubverify.py

BACKUP_ROOT = Path(os.environ.get("BACKUP_ROOT", "/backups"))
MANIFEST = os.environ.get("MANIFEST", "/opt/ubverify/manifest.json")
MIN_AGE_MIN = int(os.environ.get("MIN_AGE_MIN", "10"))
STATE_DIR = Path("/state")
DRILL_DIR = Path("/restore-drill")
REPORT_DIR = Path("/reports")

# Scan window for text-dump probes (MiB). 0 = unlimited.
SCAN_LIMIT = int(os.environ.get("SCAN_LIMIT_MB", "64")) * 2**20

# UrBackup server API (http://host:55414/x).
URBACKUP_API = os.environ.get("URBACKUP_API", "http://127.0.0.1:55414/x")
URBACKUP_USER = os.environ.get("URBACKUP_USER", "admin")
URBACKUP_PASS = os.environ.get("URBACKUP_PASS", "")

# Derive `required` from the client's server-side "Default directories to backup".
REQUIRED_FROM_SERVER = os.environ.get("REQUIRED_FROM_SERVER", "0") == "1"

# Pattern that identifies a backup directory under BACKUP_ROOT/<client>.
DEFAULT_TS_PATTERN = r"^\d{6}-\d{4}$"

# Timestamp pattern for dump filenames, used to pick the latest dump per
# database. MUST define named groups 'prefix' (database name) and 'ts'
# (sortable timestamp). Default matches e.g.
#   docmost-db.2026-12-21T19:59:55+00:00.psql.gz
DEFAULT_DUMP_TS_PATTERN = (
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
    os.environ.get("BACKUP_TS_PATTERN", DEFAULT_TS_PATTERN), "BACKUP_TS_PATTERN"
)
DUMP_TS_RE = _compile_pattern(
    os.environ.get("DUMP_TS_PATTERN", DEFAULT_DUMP_TS_PATTERN),
    "DUMP_TS_PATTERN",
    required_groups=("prefix", "ts"),
)

# Server-internal directories under BACKUP_ROOT that are not clients.
_IGNORE_ENV = os.environ.get("IGNORE_CLIENT_DIRS", "")
IGNORE_CLIENT_DIRS = {"urbackup", "urbackup_tmp_files", "clients"}
IGNORE_CLIENT_DIRS.update(x.strip() for x in _IGNORE_ENV.split(",") if x.strip())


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


# =============================================================== manifest

MANIFEST_TOP_KEYS = {"defaults", "hosts"}
SECTION_KEYS = {
    "max_age_days",
    "dump_max_age_days",
    "required",
    "flat_files",
    "configs",
    "nginx_configs",
    "dumps",
    "images",
}
AGE_KEYS = ("max_age_days", "dump_max_age_days")
DUMP_KINDS = {"postgres", "mariadb", "sqlite"}
IMAGE_KEYS = {"postgres", "mariadb"}


class ManifestError(Exception):
    pass


def pattern_errors(pat):
    errs = []
    if not isinstance(pat, str):
        errs.append(f"pattern {pat!r} must be a string")
        return errs
    if pat == "" or pat != pat.strip():
        errs.append(f"pattern {pat!r} is empty or has surrounding whitespace")
    if pat.startswith("/") or pat.startswith("\\"):
        errs.append(
            f"pattern {pat!r}: leading '/' not allowed; patterns are "
            f"relative to the backup root (write '{pat.lstrip('/\\\\')}')"
        )
    if "\\" in pat:
        errs.append(f"pattern {pat!r}: backslashes not allowed; use '/'")
    if re.match(r"^[A-Za-z]:", pat):
        errs.append(
            f"pattern {pat!r}: Windows drive prefixes not allowed; "
            f"strip the drive letter"
        )
    if ".." in pat.split("/"):
        errs.append(f"pattern {pat!r}: '..' segments not allowed")
    if pat == "**" or pat.rstrip("/").endswith("/**"):
        errs.append(
            f"pattern {pat!r}: a trailing '/**' matches directories "
            f"only; end with '/**/*' to match files at any depth"
        )
    return errs


def validate_section(cfg, label, errs):
    for k in cfg:
        if k not in SECTION_KEYS:
            errs.append(
                f"{label}: unknown key '{k}' (expected one of {sorted(SECTION_KEYS)})"
            )
    for key in AGE_KEYS:
        age = cfg.get(key)
        if age is not None and (
            not isinstance(age, (int, float)) or isinstance(age, bool) or age <= 0
        ):
            errs.append(f"{label}: {key} must be a positive number")

    for key in ("required", "flat_files", "configs", "nginx_configs"):
        v = cfg.get(key)
        if v is None:
            continue
        if not isinstance(v, list) or not all(isinstance(p, str) for p in v):
            errs.append(
                f'{label}: {key} must be a JSON array of strings, e.g. ["opt/**/*"]'
            )
            continue
        for p in v:
            for e in pattern_errors(p):
                errs.append(f"{label}: {key}: {e}")

    dumps = cfg.get("dumps")
    if dumps is not None:
        if not isinstance(dumps, dict):
            errs.append(
                f"{label}: dumps must be an object keyed by {sorted(DUMP_KINDS)}"
            )
        else:
            for kind, globs in dumps.items():
                if kind not in DUMP_KINDS:
                    errs.append(
                        f"{label}: dumps.{kind}: unknown dump kind "
                        f"(expected {sorted(DUMP_KINDS)})"
                    )
                    continue
                if (
                    globs is None
                    or not isinstance(globs, list)
                    or not all(isinstance(p, str) for p in globs)
                ):
                    errs.append(
                        f"{label}: dumps.{kind} must be a JSON array "
                        f"of strings; use [] to disable"
                    )
                    continue
                for p in globs:
                    for e in pattern_errors(p):
                        errs.append(f"{label}: dumps.{kind}: {e}")

    images = cfg.get("images")
    if images is not None:
        if not isinstance(images, dict):
            errs.append(
                f"{label}: images must be an object keyed by {sorted(IMAGE_KEYS)}"
            )
        else:
            for kind, img in images.items():
                if kind not in IMAGE_KEYS:
                    errs.append(
                        f"{label}: images.{kind}: unknown key "
                        f"(expected {sorted(IMAGE_KEYS)})"
                    )
                elif not isinstance(img, str) or not img.strip():
                    errs.append(
                        f"{label}: images.{kind} must be a non-empty image name string"
                    )


def deep_merge(base, override):
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v  # arrays and scalars replace
    return out


def load_manifest_file(path):
    p = Path(path)
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        raise ManifestError(f"manifest not found: {p}")
    except json.JSONDecodeError as e:
        raise ManifestError(f"manifest {p} is not valid JSON: {e}")


def load_manifest(path):
    """Load the manifest file (defaults+hosts) or a directory of per-host files."""
    p = Path(path)
    if p.is_file() and p.stat().st_size == 0:
        raise ManifestError(f"manifest not found (empty file): {p}")
    if p.is_dir():
        dfl = {}
        dp = p / "defaults.json"
        if dp.exists():
            dfl = load_manifest_file(dp)
            if not isinstance(dfl, dict):
                raise ManifestError(f"{dp} must contain a JSON object")
        errs = []
        validate_section(dfl, "defaults.json", errs)
        hosts = {}
        for hf in sorted(p.glob("*.json")):
            if hf.name == "defaults.json":
                continue
            section = load_manifest_file(hf)
            if not isinstance(section, dict):
                raise ManifestError(f"{hf} must contain a JSON object")
            hosts[hf.stem] = section
        if errs:
            raise ManifestError("\n".join(errs))
        return {"defaults": dfl, "hosts": hosts}

    data = load_manifest_file(p)
    if not isinstance(data, dict):
        raise ManifestError(f"manifest {p} must contain a JSON object")
    for k in data:
        if k not in MANIFEST_TOP_KEYS:
            raise ManifestError(
                f"manifest {p}: unknown top-level key '{k}' "
                f"(expected {sorted(MANIFEST_TOP_KEYS)})"
            )
    errs = []
    dfl = data.get("defaults") or {}
    if not isinstance(dfl, dict):
        raise ManifestError(f"manifest {p}: 'defaults' must be an object")
    validate_section(dfl, "defaults", errs)
    hosts = data.get("hosts") or {}
    if not isinstance(hosts, dict):
        raise ManifestError(f"manifest {p}: 'hosts' must be an object")
    for hname, section in hosts.items():
        if not isinstance(section, dict):
            errs.append(f"hosts.{hname} must be an object")
    if errs:
        raise ManifestError("\n".join(errs))
    return {"defaults": dfl, "hosts": hosts}


def host_cfg(manifest, client):
    """Merge + validate the effective config for one client."""
    errs = []
    merged = deep_merge(
        manifest.get("defaults", {}), manifest.get("hosts", {}).get(client, {})
    )
    src = (
        f"defaults+hosts.{client}"
        if client in manifest.get("hosts", {})
        else "defaults"
    )
    validate_section(merged, src, errs)
    if errs:
        raise ManifestError(f"errors for client '{client}':\n" + "\n".join(errs))
    return merged


def cfg_patterns(cfg, key):
    v = cfg.get(key)
    return list(v) if v else []


def dump_patterns(cfg, kind):
    v = (cfg.get("dumps") or {}).get(kind)
    return list(v) if v else []


# ============================================================ file helpers


def is_client_dir(p):
    return (
        p.is_dir()
        and not p.is_symlink()
        and not p.name.startswith(".")
        and p.name not in IGNORE_CLIENT_DIRS
    )


def discover_clients():
    return sorted(p.name for p in BACKUP_ROOT.iterdir() if is_client_dir(p))


def backups_for(client):
    d = BACKUP_ROOT / client
    if not d.is_dir():
        return []
    return sorted(
        (
            p
            for p in d.iterdir()
            if not p.is_symlink() and p.is_dir() and TS_RE.match(p.name)
        ),
        key=lambda p: p.name,
    )


def pick_backup(client, mode="latest", min_age_min=MIN_AGE_MIN):
    bl = backups_for(client)
    if not bl:
        return None
    if mode == "oldest":
        return bl[0]
    limit = min_age_min * 60
    settled = [b for b in bl if time.time() - b.stat().st_mtime >= limit]
    return (settled or bl)[-1]


def expand(root, patterns):
    seen, out = set(), []
    for pat in patterns:
        matches = list(root.glob(pat))
        if not matches:
            log(f"note: pattern {pat!r} matched nothing under {root}")
        for p in matches:
            if p.is_file() and p not in seen:
                seen.add(p)
                out.append(p)
    return sorted(out)


# Everything a truncated or corrupt (gzip) file can raise while being read.
READ_ERRORS = (OSError, EOFError, zlib.error)


def is_gzip(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def open_maybe_gz(path):
    return gzip.open(path, "rb") if is_gzip(path) else open(path, "rb")


def read_head(path, n=8192):
    try:
        with open_maybe_gz(path) as fh:
            return fh.read(n)
    except READ_ERRORS:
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
    except READ_ERRORS:
        return b""


def scan_for(path, needles, limit=None):
    if limit is None:
        limit = SCAN_LIMIT
    found, tail, total = set(), b"", 0
    try:
        with open_maybe_gz(path) as fh:
            while (limit == 0 or total < limit) and len(found) < len(needles):
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                buf = tail + chunk
                for n in needles:
                    if n in buf:
                        found.add(n)
                tail, total = buf[-64:], total + len(chunk)
    except READ_ERRORS:
        pass
    return found


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def materialize(src, work):
    """Copy src into work; decompress gzip to a file without the .gz suffix."""
    dst = work / src.name
    if is_gzip(src):
        if src.name.lower().endswith(".gz"):
            dst = work / src.name[:-3]
        with open_maybe_gz(src) as fin, open(dst, "wb") as fout:
            shutil.copyfileobj(fin, fout)
    else:
        shutil.copy2(src, dst)
    return dst


@contextmanager
def plain_file(src):
    """Yield a path to the uncompressed content of src, for tools that need a
    real file. Gzip content goes to a temporary directory under DRILL_DIR."""
    if not is_gzip(src):
        yield src
        return
    DRILL_DIR.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="verify-", dir=DRILL_DIR) as tmp:
        yield materialize(src, Path(tmp))


# ------------------------------------------- latest dump per database

DUMP_EXTS = (".gz", ".psql", ".sql", ".sqlite", ".dump", ".bak", ".txt")


def dump_name_parts(path):
    """('docmost-db', '2026-12-21T19:59:55+00:00') from
    'docmost-db.2026-12-21T19:59:55+00:00.psql.gz'. Unparseable -> (name, '').
    The timestamp pattern is configurable via DUMP_TS_PATTERN (see top)."""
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


def dump_time(path):
    """When a dump was taken: its filename timestamp, else its mtime."""
    try:
        ts = datetime.fromisoformat(dump_name_parts(path)[1])
    except ValueError:
        return path.stat().st_mtime
    return (ts if ts.tzinfo else ts.replace(tzinfo=UTC)).timestamp()


def backup_time(backup):
    """When a backup was started: its directory name, else its mtime."""
    try:
        return datetime.strptime(backup.name, "%y%m%d-%H%M").timestamp()
    except ValueError:
        return backup.stat().st_mtime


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


# ============================================================ checks model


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


# ================================================= UrBackup API settings


def open_server():
    """Return a logged-in urbackup_server, or None when unavailable."""
    try:
        from urbackup_api import urbackup_server
    except ImportError:
        log("python package 'urbackup_api' is not installed; API disabled")
        return None
    try:
        srv = urbackup_server(URBACKUP_API, URBACKUP_USER, URBACKUP_PASS)
        if srv.login():
            return srv
        log("urbackup API login failed")
    except Exception as e:
        log(f"urbackup API error: {type(e).__name__}: {e}")
    return None


def get_client_setting(srv, client, setting: str):
    fn = getattr(srv, "get_client_settings", None)
    if fn is None:
        return None
    try:
        st = fn(client)
    except Exception as e:
        log(f"get_client_settings({client}) failed: {type(e).__name__}: {e}")
        return None
    if not st:
        return None
    raw = st.get(setting) if isinstance(st, dict) else getattr(st, setting, None)
    if isinstance(raw, dict) and "value" in raw:
        return raw["value"]
    return raw


def get_client_default_dirs(srv, client):
    """The client's effective 'Default directories to backup' string, or None."""
    st = get_client_setting(srv, client, "default_dirs")
    if isinstance(st, str) and st.strip():
        return st
    return None


def parse_default_dirs(value):
    """'/etc/;/home/db-backups/;C:\\foo|foo' -> ['/etc/', '/home/db-backups/',
    'C:\\foo'].  Entries may carry a '|name' suffix, which is stripped."""
    if not value:
        return []
    items = value if isinstance(value, list) else str(value).split(";")
    out = []
    for it in items:
        it = str(it).strip()
        if "|" in it:
            it = it.rsplit("|", 1)[0].strip()
        if it:
            out.append(it)
    return out


def derive_required(root, entries):
    """Map absolute 'Default directories to backup' entries to `required` globs.

    Each entry is mapped from itself only - a parent path is never synthesised
    ('/home/db-backups/' never yields 'home/**/*').

    UrBackup's on-disk layout depends on what else the client backs up: with
    only '/home/db-backups/' configured, the tree may be stored directly as
    'db-backups/' (the parent 'home/' is not in the backup unless '/home/' is
    separately configured), while a client that also backs up '/home/' stores
    'home/db-backups/'.  Each entry is therefore probed against the selected
    backup, in this order:

      1. <rel>      exists as a file  -> exact pattern '<rel>'
      2. <rel>/     exists as a dir   -> '<rel>/**/*'
      3. <leaf>     exists as a file  -> '<leaf>'            (parent stripped,
                                                       reason logged)
      4. <leaf>/    exists as a dir   -> '<leaf>/**/*'       (parent stripped,
                                                       reason logged)
      5. neither    -> keep '<rel>/**/*'; the structure check fails loudly,
                       showing which entry could not be located.

    Returns (patterns, errors).
    """
    pats, errs = [], []
    for raw in entries:
        if re.match(r"^[A-Za-z]:", raw) or raw.startswith("\\\\"):
            errs.append(f"{raw!r}: Windows path not derivable; skipped")
            continue
        rel = raw.replace("\\", "/").strip("/")
        if not rel:
            continue
        if ".." in rel.split("/"):
            errs.append(f"{raw!r}: '..' not allowed; skipped")
            continue
        leaf = rel.rsplit("/", 1)[-1]
        if (root / rel).is_file():
            pat, note = rel, None
        elif (root / rel).is_dir():
            pat, note = f"{rel}/**/*", None
        elif (root / leaf).is_file():
            pat = leaf
            note = f"{raw!r} stored as '{leaf}' (parent not in backup)"
        elif (root / leaf).is_dir():
            pat = f"{leaf}/**/*"
            note = f"{raw!r} stored as '{leaf}/**/*' (parent not in backup)"
        else:
            pat = f"{rel}/**/*"
            note = (
                f"{raw!r} found neither as '{rel}' nor '{leaf}' under "
                f"{root}; pattern kept and will fail the structure check"
            )
        bad = pattern_errors(pat)
        if bad:
            errs.extend(f"{raw!r}: {e}" for e in bad)
            continue
        if note:
            log(f"[required-from-server] {note}")
        if pat not in pats:
            pats.append(pat)
    return pats, errs
