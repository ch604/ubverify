#!/usr/bin/env python3
"""ubnotify.py - poll the UrBackup server, notify via ntfy, trigger verification.

Polls the UrBackup API on POLL_SECONDS:
  * when a client's last file/image backup timestamp advances, runs
    `ubverify.py verify --client <name>` and publishes a low-priority ntfy
    with free disk space and per-client backup counts;
  * publishes a high-priority ntfy when UrBackup reports a failed backup,
    when verification fails, when a client is stale beyond STALE_DAYS, or
    when the API has been unreachable for over 6 hours;
  * runs `ubverify.py drill --client <name>` for all clients in a background
    thread when DRILL_ENABLE=1 and the last drill is older than
    DRILL_MAX_AGE_DAYS (a failed drill retries daily).

First run seeds tracking state and does not notify, so restarts are quiet.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time

import ubcommon as ub

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "300"))
STALE_DAYS = int(os.environ.get("STALE_DAYS", "3"))
DRILL_ENABLE = os.environ.get("DRILL_ENABLE", "0") == "1"
DRILL_MAX_AGE_DAYS = int(os.environ.get("DRILL_MAX_AGE_DAYS", "35"))
DRILL_RETRY_HOURS = int(os.environ.get("DRILL_RETRY_HOURS", "24"))
FREE_SPACE_PATH = os.environ.get("FREE_SPACE_PATH", str(ub.BACKUP_ROOT.parent))
STATE_FILE = ub.STATE_DIR / "notifier.json"
UBVERIFY = ub.BASE_DIR / "ubverify.py"


def log(msg):
    ub.log(msg)


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError, json.JSONDecodeError:
        return {}


def save_state(st):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True))
    os.replace(tmp, STATE_FILE)


def disk_free():
    try:
        u = shutil.disk_usage(FREE_SPACE_PATH)
        return (
            f"{u.free / 2**30:.1f} GiB free of {u.total / 2**30:.1f} GiB "
            f"({u.free / u.total * 100:.0f}%)"
        )
    except OSError as e:
        return f"disk info unavailable: {e}"


def usage_by_name(srv):
    """Per-client usage from whichever wrapper method is installed."""
    for meth in ("get_usage_typed", "get_usage_stats", "get_usage"):
        fn = getattr(srv, meth, None)
        if fn is None:
            continue
        try:
            entries = fn() or []
        except Exception as e:
            log(f"{meth} failed: {type(e).__name__}: {e}")
            continue
        out = {}
        for e in entries:
            name = e.get("name") if isinstance(e, dict) else getattr(e, "name", None)
            if name:
                out[name] = e
        return out
    return {}


def usage_summary(entry):
    if entry is None:
        return "usage: unavailable"

    def get(attr, default="?"):
        if isinstance(entry, dict):
            return entry.get(attr, default)
        return getattr(entry, attr, default)

    parts = []
    used = get("used")
    if isinstance(used, (int, float)):
        parts.append(f"used {used / 2**30:.1f} GiB")
    for attr in ("files", "images"):
        v = get(attr)
        if isinstance(v, (int, float)):
            parts.append(f"{attr} {int(v)}")
    return ", ".join(parts) if parts else "usage: fields unknown"


def run_ubverify(client, mode):
    r = subprocess.run(
        [sys.executable, UBVERIFY, "--client", client, mode],
        capture_output=True,
        text=True,
    )
    if r.returncode == 0:
        return True, "ok"
    tail = (r.stdout + r.stderr).strip().splitlines()[-8:]
    return False, "\n".join(tail) or f"exit {r.returncode}"


def images_enabled(srv, client):
    """False when UrBackup's 'Do not do image backups' (no_images) is truthy.
    None when the setting cannot be read"""
    try:
        s = ub.get_client_setting(srv, client, "no_images")
        if isinstance(s, bool):
            return not s
        return str(s).strip().lower() not in ("1", "true", "yes", "on")
    except Exception:
        return None


def poll_once(srv, state):
    status = srv.get_status() if srv else None
    if status is None:
        return False  # caller handles API-missing alerting
    usage = usage_by_name(srv)
    known = state.setdefault("clients", {})
    events = []

    for c in status:
        name = c.get("name")
        if not name or name in ub.IGNORE_CLIENT_DIRS:
            continue
        prev = known.get(name, {})
        last_backup, last_backup_image = c.get("lastbackup"), c.get(
            "lastbackup_image")
        image_state = images_enabled(srv, name)
        image_attempted = (last_backup_image or 0) > 0
        changed = last_backup != prev.get(
            "lastbackup") or last_backup_image != prev.get("lastbackup_image")

        if changed:
            if c.get("file_ok") is False:
                events.append(("high", f"Backup failed: {name}",
                               "UrBackup reports file_ok=false"))
            elif image_state is True or (image_state is None
                                         and image_attempted
                                         and c.get("image_ok") is False):
                events.append((
                    "high",
                    f"Image backup failed: {name}",
                    "UrBackup reports image_ok=false",
                ))
            else:
                ok, detail = run_ubverify(name, "verify")
                if ok:
                    events.append((
                        "low",
                        f"Backup complete: {name}",
                        f"{disk_free()}\n{usage_summary(usage.get(name))}\n"
                        f"verify: ok",
                    ))
                else:
                    events.append((
                        "high",
                        f"Backup verification FAILED: {name}",
                        f"{disk_free()}\n{detail}",
                    ))

        # staleness
        if not image_state:
            # image backups disabled, our staleness depends only on last file backup
            last = last_backup
        else:
            last = max([
                x for x in (last_backup, last_backup_image)
                if isinstance(x, (int, float))
            ],
                       default=0)
        if last and time.time() - last > STALE_DAYS * 86400:
            if not state.get(f"stale_{name}"):
                state[f"stale_{name}"] = True
                events.append((
                    "high",
                    f"Client stale: {name}",
                    f"last backup "
                    f"{int((time.time() - last) / 86400)} d ago "
                    f"(limit {STALE_DAYS})",
                ))
        else:
            state.pop(f"stale_{name}", None)

        known[name] = {
            "lastbackup": last_backup,
            "lastbackup_image": last_backup_image
        }

    for pr, title, body in events:
        ub.ntfy(
            title,
            body,
            priority=pr,
            tags="rotating_light" if pr == "high" else "white_check_mark",
        )
        log(f"ntfy [{pr}] {title}")
    return True


# --------------------------------------------------------------- drill loop

_drill_lock = threading.Lock()
_drill_running = False


def drill_due(state):
    last = state.get("last_drill")
    if not last:
        return True
    return time.time() - last > DRILL_MAX_AGE_DAYS * 86400


def drill_retry_blocked(state):
    lf = state.get("last_drill_attempt")
    return bool(lf) and (time.time() - lf) < DRILL_RETRY_HOURS * 3600


def run_monthly_drill():
    global _drill_running
    with _drill_lock:
        if _drill_running:
            return
        _drill_running = True
    try:
        state = load_state()
        state["last_drill_attempt"] = time.time()
        save_state(state)
        failures = []
        clients = ub.discover_clients()
        for client in clients:
            ok, detail = run_ubverify(client, "drill")
            if not ok:
                failures.append(f"{client}: {detail.splitlines()[-1]}")
        state = load_state()
        state["last_drill_attempt"] = time.time()
        if failures:
            state["last_drill_failed"] = time.time()
            ub.ntfy(
                "Restore drill FAILED",
                "\n".join(failures),
                priority="high",
                tags="rotating_light",
            )
        else:
            state["last_drill"] = time.time()
            ub.ntfy(
                "Restore drill OK",
                f"all {len(clients)} client(s) drilled; {disk_free()}",
                priority="low",
                tags="white_check_mark",
            )
        save_state(state)
        log(f"monthly drill finished: {len(failures)} failure(s) of {len(clients)}")
    finally:
        with _drill_lock:
            _drill_running = False


# --------------------------------------------------------------------- main


def main():
    ub.STATE_DIR.mkdir(parents=True, exist_ok=True)
    api_down_since = None
    api_alerted = False
    log(
        f"ubnotify starting: api={ub.URBACKUP_API} poll={POLL_SECONDS}s "
        f"drill={'on' if DRILL_ENABLE else 'off'}"
    )
    while True:
        srv = ub.open_server()
        state = load_state()
        if srv is None:
            if api_down_since is None:
                api_down_since = time.time()
            if not api_alerted and time.time() - api_down_since > 6 * 3600:
                ub.ntfy(
                    "UrBackup API unreachable",
                    f"cannot reach {ub.URBACKUP_API} for over 6 hours",
                    priority="high",
                    tags="rotating_light",
                )
                api_alerted = True
        else:
            api_down_since = None
            api_alerted = False
            try:
                poll_once(srv, state)
                save_state(state)
            except Exception as e:
                log(f"poll error: {type(e).__name__}: {e}")

        if DRILL_ENABLE:
            try:
                if drill_due(state) and not drill_retry_blocked(state):
                    threading.Thread(target=run_monthly_drill, daemon=True).start()
            except Exception as e:
                log(f"drill scheduling error: {type(e).__name__}: {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
