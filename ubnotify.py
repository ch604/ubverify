#!/usr/bin/env python3
"""ubnotify.py - poll the UrBackup server, notify via ntfy, trigger verification.

Polls the UrBackup API on POLL_SECONDS:
  * when a client's last file/image backup timestamp advances, runs
    `ubverify.py --client <name> verify` and publishes a low-priority ntfy
    with free disk space and per-client backup counts;
  * publishes a high-priority ntfy when UrBackup reports a failed backup,
    when verification fails, when a client is stale beyond STALE_DAYS, or
    when the API has been unreachable for over 6 hours;
  * runs `ubverify.py --client <name> drill` for all clients in a background
    thread when DRILL_ENABLE=1 and the last drill is older than
    DRILL_MAX_AGE_DAYS (a failed drill retries daily).

First run seeds tracking state and does not notify, so restarts are quiet.
"""

import json
import os
import re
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
FREE_SPACE_PATH = os.environ.get("FREE_SPACE_PATH", str(ub.BACKUP_ROOT))
STATE_FILE = ub.STATE_DIR / "notifier.json"
UBVERIFY = ub.BASE_DIR / "ubverify.py"

# Failed checks as logged by ubcommon.Checks: "[time] FAIL [group] name: detail"
FAIL_LINE_RE = re.compile(r"^\[[^\]]+\] FAIL (.*)")
WARN_LINE_RE = re.compile(r"^\[[^\]]+\] WARN (.*)")

# The poll loop and the drill thread both write the state file. The drill keys
# belong to the drill thread; the poll loop owns everything else.
DRILL_KEYS = ("last_drill", "last_drill_attempt", "last_drill_failed")
_state_lock = threading.Lock()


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


def save_poll_state(state):
    """Save the poll loop's state, keeping the drill keys that are on disk."""
    with _state_lock:
        saved = load_state()
        merged = {k: v for k, v in state.items() if k not in DRILL_KEYS}
        merged.update({k: saved[k] for k in DRILL_KEYS if k in saved})
        save_state(merged)


def update_drill_state(**values):
    with _state_lock:
        save_state({**load_state(), **values})


def format_size(size):
    """Bytes as text in the largest fitting unit: 1.5 * 2**40 -> '1.5 TiB'."""
    size /= 2**20
    for unit in ("MiB", "GiB", "TiB"):
        if round(size, 1) < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PiB"


def disk_free():
    try:
        u = shutil.disk_usage(FREE_SPACE_PATH)
        return (
            f"{format_size(u.free)} free of {format_size(u.total)} "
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
        for entry in entries:
            if isinstance(entry, dict):
                name = entry.get("name")
            else:
                name = getattr(entry, "name", None)
            if name:
                out[name] = entry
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
        parts.append(f"Total used space {format_size(used)}")
    for attr in ("files", "images"):
        v = get(attr)
        if isinstance(v, (int, float)) and v > 0:
            parts.append(f"{format_size(int(v))} of {attr}")
    return ", ".join(parts) if parts else "usage: fields unknown"


def run_ubverify(client, mode, *flags):
    """Run ubverify.py for one client; return (ok, failure details)."""
    r = subprocess.run(
        [sys.executable, str(UBVERIFY), "--client", client, *flags, mode],
        check=False,
        capture_output=True,
        text=True,
        # this daemon sends the notification; keep the child from sending its own
        env={**os.environ, "NTFY_TOPIC": ""},
    )
    lines = (r.stdout + r.stderr).strip().splitlines()
    for ln in lines:
        if m := WARN_LINE_RE.match(ln):
            log(f"{mode} {client}: WARN {m.group(1)}")
    if r.returncode == 0:
        return True, "ok"
    failed = [m.group(1) for ln in lines if (m := FAIL_LINE_RE.match(ln))]
    return False, "\n".join(failed[:8] or lines[-8:]) or f"exit {r.returncode}"


def images_enabled(srv, client):
    """False when UrBackup's 'Do not do image backups' (no_images) is truthy.
    None when the setting cannot be read"""
    s = ub.get_client_setting(srv, client, "no_images")
    if s is None:
        return None
    return str(s).strip().lower() not in ("1", "true", "yes", "on")


def backup_events(client, prev, image_state, usage):
    """Notifications for a client whose backup timestamps changed."""
    name = client["name"]
    file_changed = client.get("lastbackup") != prev.get("lastbackup")
    image_time = client.get("lastbackup_image")
    if not file_changed and image_time == prev.get("lastbackup_image"):
        return []
    if client.get("file_ok") is False:
        return [("high", f"Backup failed: {name}", "UrBackup reports file_ok=false")]

    events = []
    image_attempted = isinstance(image_time, (int, float)) and image_time > 0
    if image_state is not False and image_attempted and client.get("image_ok") is False:
        events.append(
            (
                "high",
                f"Image backup failed: {name}",
                "UrBackup reports image_ok=false",
            )
        )
        if not file_changed:
            return events

    # A file backup that UrBackup reports as complete needs no settling time;
    # waiting for it would verify the previous backup instead.
    flags = ("--min-age", "0") if file_changed else ()
    ok, detail = run_ubverify(name, "verify", *flags)
    if ok:
        body = f"{disk_free()}\n{usage_summary(usage.get(name))}\nverify: ok"
        events.append(("low", f"Backup complete: {name}", body))
    else:
        body = f"{disk_free()}\n{detail}"
        events.append(("high", f"Backup verification FAILED: {name}", body))
    return events


def stale_events(client, image_state, state):
    """One notification when a client goes stale; resets once it recovers."""
    name = client["name"]
    times = [client.get("lastbackup")]
    if image_state:
        times.append(client.get("lastbackup_image"))
    last = max((t for t in times if isinstance(t, (int, float))), default=0)
    key = f"stale_{name}"
    if not last or time.time() - last <= STALE_DAYS * 86400:
        state.pop(key, None)
        return []
    if state.get(key):
        return []
    state[key] = True
    days = int((time.time() - last) / 86400)
    return [
        (
            "high",
            f"Client stale: {name}",
            f"last backup {days} d ago (limit {STALE_DAYS})",
        )
    ]


def send_events(events):
    for priority, title, body in events:
        tags = "rotating_light" if priority == "high" else "white_check_mark"
        ub.ntfy(title, body, priority=priority, tags=tags)
        log(f"ntfy [{priority}] {title}")


def poll_once(srv, state):
    """Check every client once, updating state. False when there is no status."""
    status = srv.get_status()
    if status is None:
        log("urbackup API returned no status")
        return False
    first_run = "clients" not in state
    known = state.setdefault("clients", {})
    usage = usage_by_name(srv)
    events = []

    for client in status:
        name = client.get("name")
        if not name or name in ub.IGNORE_CLIENT_DIRS:
            continue
        if not first_run:
            image_state = images_enabled(srv, name)
            events += backup_events(client, known.get(name, {}), image_state, usage)
            events += stale_events(client, image_state, state)
        known[name] = {
            "lastbackup": client.get("lastbackup"),
            "lastbackup_image": client.get("lastbackup_image"),
        }

    if first_run:
        log(f"first run: tracking {len(known)} client(s), no notifications sent")
    send_events(events)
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
        update_drill_state(last_drill_attempt=time.time())
        failures = []
        clients = ub.discover_clients()
        for client in clients:
            ok, detail = run_ubverify(client, "drill")
            if not ok:
                failures.append(f"{client}: {detail}")
        now = time.time()
        if failures:
            update_drill_state(last_drill_attempt=now, last_drill_failed=now)
            ub.ntfy(
                "Restore drill FAILED",
                "\n".join(failures),
                priority="high",
                tags="rotating_light",
            )
        else:
            update_drill_state(last_drill_attempt=now, last_drill=now)
            ub.ntfy(
                "Restore drill OK",
                f"all {len(clients)} client(s) drilled; {disk_free()}",
                priority="low",
                tags="white_check_mark",
            )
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
                if poll_once(srv, state):
                    save_poll_state(state)
            except Exception as e:
                log(f"poll error: {type(e).__name__}: {e}")

        if DRILL_ENABLE:
            try:
                state = load_state()  # the drill thread may have updated it
                if drill_due(state) and not drill_retry_blocked(state):
                    threading.Thread(target=run_monthly_drill, daemon=True).start()
            except Exception as e:
                log(f"drill scheduling error: {type(e).__name__}: {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
