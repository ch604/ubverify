#!/usr/bin/env python3
"""ubcommon.py - shared library for ubverify.py and ubnotify.py.

Contains environment configuration, ntfy publishing, manifest loading and
validation, backup/dump discovery helpers, the Checks result model, and the
UrBackup API client used to read per-client settings.
"""

import base64
import gzip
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

from urbackup_api import urbackup_server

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
    """Compile a regex from the environment, exiting with a clear message."""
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
    """Print a timestamped line."""
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


def ntfy(title, body, priority="low"):
    """Publish a notification; failures are logged, never raised."""
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        return
    if not title.isascii():  # HTTP headers are ASCII; ntfy decodes RFC 2047
        title = f"=?UTF-8?B?{base64.b64encode(title.encode()).decode()}?="
    headers = {
        "Title": title,
        "Priority": priority,
        "Tags": "rotating_light" if priority == "high" else "white_check_mark",
        "Content-Type": "text/plain; charset=utf-8",
    }
    token = os.environ.get("NTFY_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = os.environ.get("NTFY_URL", "https://ntfy.sh").rstrip("/")
    req = urllib.request.Request(
        f"{base}/{topic}", data=body.encode(), method="POST", headers=headers
    )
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
GLOB_KEYS = ("required", "flat_files", "configs", "nginx_configs")
AGE_KEYS = ("max_age_days", "dump_max_age_days")
DUMP_KINDS = {"postgres", "mariadb", "sqlite"}
IMAGE_KEYS = {"postgres", "mariadb"}
DATABASE_KEYS = {"type", "test_image", "prefix"}


class ManifestError(Exception):
    """The manifest is missing or invalid; the message lists every problem."""


def pattern_errors(pat):
    """Reasons why a glob is not allowed; empty when it is fine."""
    errs = []
    if pat == "" or pat != pat.strip():
        errs.append(f"pattern {pat!r} is empty or has surrounding whitespace")
    if pat.startswith(("/", "\\")):
        errs.append(
            f"pattern {pat!r}: leading '/' not allowed; patterns are "
            f"relative to the backup root (write '{pat.lstrip('/\\')}')"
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


def glob_list_errors(value):
    """Problems with a manifest value that must be a list of globs."""
    if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
        return ['must be a JSON array of strings, e.g. ["opt/**/*"]; use [] to disable']
    return [e for p in value for e in pattern_errors(p)]


def object_errors(cfg, key, allowed, value_errors):
    """Problems with a manifest object whose keys are limited to `allowed`."""
    value = cfg.get(key)
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"{key}: must be an object keyed by {sorted(allowed)}"]
    errs = []
    for k, v in value.items():
        if k not in allowed:
            errs.append(f"{key}.{k}: unknown key (expected {sorted(allowed)})")
        else:
            errs += [f"{key}.{k}: {e}" for e in value_errors(v)]
    return errs


def image_errors(value):
    """Problems with a container image name."""
    if isinstance(value, str) and value.strip():
        return []
    return ["must be a non-empty image name string"]


def dump_path_errors(value):
    """Problems with `dumps.path`, the directory of the named dumps."""
    if not isinstance(value, str):
        return ["must be a directory name string"]
    if any(c in value for c in "*?["):
        return [f"{value!r}: wildcards not allowed; name one directory"]
    return pattern_errors(value)


def database_errors(db):
    """Problems with the settings of one named database."""
    errs = [
        f"{k}: unknown key (expected one of {sorted(DATABASE_KEYS)})"
        for k in db
        if k not in DATABASE_KEYS
    ]
    kind = db.get("type")
    if kind not in sorted(DUMP_KINDS):
        errs.append(f"type: must be one of {sorted(DUMP_KINDS)}")
    if "test_image" in db:
        errs += [f"test_image: {e}" for e in image_errors(db["test_image"])]
        if kind == "sqlite":
            errs.append("test_image: not used for sqlite, which needs no container")
    prefix = db.get("prefix", "x")
    if not isinstance(prefix, str) or not prefix.strip() or "/" in prefix:
        errs.append("prefix: must be the start of a file name, without '/'")
    return errs


def dumps_errors(dumps):
    """Problems with `dumps`: named databases, and globs per dump kind."""
    if dumps is None:
        return []
    if not isinstance(dumps, dict):
        return ["dumps: must be an object"]
    errs = []
    for key, value in dumps.items():
        if key == "path":
            found = dump_path_errors(value)
        elif isinstance(value, dict):
            found = database_errors(value)
        elif key in DUMP_KINDS:
            found = glob_list_errors(value)
        elif value is None:  # drops a database inherited from defaults
            found = []
        else:
            found = [
                (
                    f"unknown key (expected {sorted(DUMP_KINDS)}, or a database "
                    f'name with an object such as {{"type": "postgres"}})'
                )
            ]
        errs += [f"dumps.{key}: {e}" for e in found]
    return errs


def section_errors(cfg):
    """All problems in one manifest section (defaults, or a merged host)."""
    errs = [
        f"{k}: unknown key (expected one of {sorted(SECTION_KEYS)})"
        for k in cfg
        if k not in SECTION_KEYS
    ]
    for key in AGE_KEYS:
        age = cfg.get(key)
        if age is not None and (
            not isinstance(age, (int, float)) or isinstance(age, bool) or age <= 0
        ):
            errs.append(f"{key}: must be a positive number")
    for key in GLOB_KEYS:
        if cfg.get(key) is not None:
            errs += [f"{key}: {e}" for e in glob_list_errors(cfg[key])]
    errs += dumps_errors(cfg.get("dumps"))
    errs += object_errors(cfg, "images", IMAGE_KEYS, image_errors)
    return errs


def deep_merge(base, override):
    """Merge override into base: objects per key, arrays and scalars replace."""
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v  # arrays and scalars replace
    return out


def read_json_object(path):
    """Read a manifest file that must contain a JSON object."""
    try:
        text = path.read_text()
        if not text:  # the image ships an empty placeholder
            raise ManifestError(f"manifest not found (empty file): {path}")
        data = json.loads(text)
    except FileNotFoundError:
        raise ManifestError(f"manifest not found: {path}")
    except json.JSONDecodeError as e:
        raise ManifestError(f"manifest {path} is not valid JSON: {e}")
    if not isinstance(data, dict):
        raise ManifestError(f"manifest {path} must contain a JSON object")
    return data


def load_manifest(path):
    """Load the manifest file (defaults+hosts) or a directory of per-host files."""
    path = Path(path)
    if path.is_dir():
        hosts = {f.stem: read_json_object(f) for f in sorted(path.glob("*.json"))}
        if not hosts:
            raise ManifestError(f"no .json files in manifest directory: {path}")
        data = {"defaults": hosts.pop("defaults", {}), "hosts": hosts}
    else:
        data = read_json_object(path)

    errs = [
        f"{k}: unknown top-level key (expected {sorted(MANIFEST_TOP_KEYS)})"
        for k in data
        if k not in MANIFEST_TOP_KEYS
    ]
    defaults, hosts = data.get("defaults") or {}, data.get("hosts") or {}
    if isinstance(defaults, dict):
        errs += [f"defaults.{e}" for e in section_errors(defaults)]
    else:
        errs.append("defaults: must be an object")
    if isinstance(hosts, dict):
        errs += [
            f"hosts.{name}: must be an object"
            for name, section in hosts.items()
            if not isinstance(section, dict)
        ]
    else:
        errs.append("hosts: must be an object")
    if errs:
        raise ManifestError(f"errors in {path}:\n" + "\n".join(errs))
    return {"defaults": defaults, "hosts": hosts}


def host_cfg(manifest, client):
    """Merge and validate the effective config for one client."""
    merged = deep_merge(manifest["defaults"], manifest["hosts"].get(client, {}))
    errs = section_errors(merged)
    if errs:
        raise ManifestError(f"errors for client '{client}':\n" + "\n".join(errs))
    return merged


def cfg_patterns(cfg, key):
    """The configured globs for a top-level key, or []."""
    v = cfg.get(key)
    return list(v) if v else []


def dump_patterns(cfg, kind):
    """The configured globs for one dump kind, or []."""
    v = (cfg.get("dumps") or {}).get(kind)
    return list(v) if isinstance(v, list) else []


def dump_databases(cfg):
    """The databases configured by name: name -> its settings."""
    dumps = cfg.get("dumps") or {}
    return {name: v for name, v in dumps.items() if isinstance(v, dict)}


# ============================================================ file helpers


def is_client_dir(p):
    """Whether a directory under BACKUP_ROOT belongs to a client."""
    return (
        p.is_dir()
        and not p.is_symlink()
        and not p.name.startswith(".")
        and p.name not in IGNORE_CLIENT_DIRS
    )


def discover_clients():
    """Names of all clients with a directory under BACKUP_ROOT."""
    return sorted(p.name for p in BACKUP_ROOT.iterdir() if is_client_dir(p))


def backups_for(client):
    """A client's backup directories, oldest first."""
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
    """The oldest or latest backup, or None. Latest prefers backups untouched for
    min_age_min minutes, so that a running backup is not checked."""
    backups = backups_for(client)
    if not backups:
        return None
    if mode == "oldest":
        return backups[0]
    cutoff = time.time() - min_age_min * 60
    settled = [b for b in backups if b.stat().st_mtime <= cutoff]
    return (settled or backups)[-1]


def expand(root, patterns):
    """All files under root matching any of the globs, sorted."""
    found = set()
    for pat in patterns:
        matches = list(root.glob(pat))
        if not matches:
            log(f"note: pattern {pat!r} matched nothing under {root}")
        found.update(p for p in matches if p.is_file())
    return sorted(found)


# Everything a truncated or corrupt (gzip) file can raise while being read.
READ_ERRORS = (OSError, EOFError, zlib.error)


def is_gzip(path):
    """Whether a file has the gzip signature, whatever its name."""
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def open_maybe_gz(path):
    """Open a file for reading, decompressing it if it is gzip."""
    return gzip.open(path, "rb") if is_gzip(path) else open(path, "rb")


def read_head(path, n=8192):
    """The first n (decompressed) bytes, or nothing if unreadable."""
    try:
        with open_maybe_gz(path) as fh:
            return fh.read(n)
    except READ_ERRORS:
        return b""


def read_tail(path, n=4096):
    """The last n (decompressed) bytes, or nothing if any part is unreadable."""
    try:
        buf = b""
        with open_maybe_gz(path) as fh:
            while chunk := fh.read(1 << 20):
                buf = (buf + chunk)[-n:]
        return buf
    except READ_ERRORS:
        return b""


def contains(path, needle):
    """Whether needle occurs in the first SCAN_LIMIT (decompressed) bytes."""
    tail, total = b"", 0
    try:
        with open_maybe_gz(path) as fh:
            while (SCAN_LIMIT == 0 or total < SCAN_LIMIT) and (
                chunk := fh.read(1 << 20)
            ):
                if needle in tail + chunk:
                    return True
                tail, total = chunk[-len(needle) :], total + len(chunk)
    except READ_ERRORS:
        pass
    return False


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
    name = Path(path.name)
    while name.suffix.lower() in DUMP_EXTS:
        name = Path(name.stem)
    m = DUMP_TS_RE.match(name.name)
    return (m.group("prefix"), m.group("ts")) if m else (name.name, "")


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
    """The newest file per database; the others are only mentioned in the log."""
    groups = {}
    for f in files:
        prefix, ts = dump_name_parts(f)
        groups.setdefault(prefix, []).append((ts, f.stat().st_mtime, f))
    latest = [max(groups[prefix])[-1] for prefix in sorted(groups)]
    skipped = [f.name for f in files if f not in latest]
    if skipped:
        log(
            f"[{group}] {kind}: checking latest dump per database, skipping "
            f"{len(skipped)} older dump(s): {', '.join(skipped[:5])}"
            + (" ..." if len(skipped) > 5 else "")
        )
    return latest


# ============================================================ checks model


class Checks:
    """Collects the results of one run for logging, ntfy and JUnit."""

    def __init__(self):
        self.items = []

    def add(self, group, name, ok, detail="", warn=False):
        """Record and log one result; a failed check with warn=True only warns."""
        status = "pass" if ok else ("warn" if warn else "fail")
        self.items.append(
            {"group": group, "name": name, "status": status, "detail": str(detail)}
        )
        log(f"{status.upper():4} [{group}] {name}: {detail}")
        return ok

    def failures(self):
        """The failed results, without warnings."""
        return [c for c in self.items if c["status"] == "fail"]

    def junit(self, path, suite="ubverify"):
        """Write the results as a JUnit XML report."""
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


# ========================================================== UrBackup API


class UrBackup:
    """A logged-in UrBackup API session: the only place that talks to the server.

    Settings are read once per client and session. A setting or usage that cannot
    be read is logged and reported as missing; it never raises.
    """

    def __init__(self, server):
        self._server = server
        self._settings = {}

    @classmethod
    def connect(cls):
        """Log in with the URBACKUP_* settings; None when that is not possible."""
        try:
            server = urbackup_server(URBACKUP_API, URBACKUP_USER, URBACKUP_PASS)
            if server.login():
                return cls(server)
            log("urbackup API login failed")
        except Exception as e:
            log(f"urbackup API error: {type(e).__name__}: {e}")
        return None

    def clients(self):
        """Status of every client as a list of dicts, or None without an answer."""
        return self._server.get_status()

    def usage(self):
        """Storage usage dicts (used, files and images in bytes) by client name."""
        try:
            return {u["name"]: u for u in self._server.get_usage() or []}
        except Exception as e:
            log(f"reading usage failed: {type(e).__name__}: {e}")
            return {}

    def setting(self, client, name):
        """One effective client setting, or None when it is unset or unreadable."""
        if client not in self._settings:
            try:
                settings = self._server.get_client_settings(client)
            except Exception as e:
                log(f"reading settings of {client} failed: {type(e).__name__}: {e}")
                settings = None
            self._settings[client] = settings or {}
        value = self._settings[client].get(name)
        if isinstance(value, dict) and "value" in value:
            return value["value"]
        return value

    def images_enabled(self, client):
        """Whether the client makes image backups; None when that is unknown."""
        no_images = self.setting(client, "no_images")
        if no_images is None:
            return None
        return str(no_images).strip().lower() not in ("1", "true", "yes", "on")

    def default_dirs(self, client):
        """The paths in 'Default directories to backup', or []."""
        return parse_default_dirs(self.setting(client, "default_dirs"))


def parse_default_dirs(value):
    """'/etc/;/home/db-backups/;C:\\foo|foo' -> ['/etc/', '/home/db-backups/',
    'C:\\foo'].  Entries may carry a '|name' suffix, which is stripped."""
    items = (item.rsplit("|", 1)[0].strip() for item in (value or "").split(";"))
    return [item for item in items if item]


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
        for path in (rel, leaf):
            if (root / path).exists():
                pat = f"{path}/**/*" if (root / path).is_dir() else path
                break
        else:
            path, pat = None, f"{rel}/**/*"
        bad = pattern_errors(pat)
        if bad:
            errs.extend(f"{raw!r}: {e}" for e in bad)
            continue
        if path is None:
            log(
                f"[required-from-server] {raw!r} found neither as '{rel}' nor "
                f"'{leaf}' under {root}; the structure check will fail"
            )
        elif path != rel:
            log(
                f"[required-from-server] {raw!r} stored as '{pat}' "
                f"(parent not in backup)"
            )
        if pat not in pats:
            pats.append(pat)
    return pats, errs
