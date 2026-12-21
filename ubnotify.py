#!/usr/bin/env python3
"""ubnotify.py - ntfy notifications for UrBackup with automatic verification
and a built-in monthly restore drill.

Polls the UrBackup web API. When a client's last file/image backup timestamp
moves forward:
  * image backup  -> low priority ntfy (disk free + per-host backup counts)
  * file backup   -> ubverify.py verify is run; low priority on success,
                     high priority on failure (or when UrBackup reports errors)

Also sends a daily reminder when a client is stale, and runs ubverify.py drill
in a background thread when the last drill is older than DRILL_MAX_AGE_DAYS
(retries daily after a failed drill). No external cron or CI needed.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

API_URL = os.environ.get("URBACKUP_API", "http://127.0.0.1:55414/x")
API_USER = os.environ.get("URBACKUP_USER", "admin")
API_PASS = os.environ.get("URBACKUP_PASS", "")
BACKUP_ROOT = Path(os.environ.get("BACKUP_ROOT", "/backups"))
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))
STATE_FILE = STATE_DIR / "notify-state.json"
LAST_DRILL = STATE_DIR / "last_drill.json"
POLL = int(os.environ.get("POLL_SECONDS", "60"))
STALE_DAYS = int(os.environ.get("STALE_DAYS", "3"))
DRILL_MAX_AGE_DAYS = int(os.environ.get("DRILL_MAX_AGE_DAYS", "35"))
DRILL_ENABLE = os.environ.get("DRILL_ENABLE", "1").lower() not in ("0", "false", "no")
VERIFY_SCRIPT = os.environ.get("VERIFY_SCRIPT", "/opt/ubverify/ubverify.py")

drill_thread = None


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


def ntfy(title, body, priority="default", tags=""):
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        log(f"NTFY_TOPIC not set; dropping notification: {title}")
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


def num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def ts(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def disk_free():
    try:
        du = shutil.disk_usage(BACKUP_ROOT)
        return (
            f"{du.free / 2**30:.1f} GiB of {du.total / 2**30:.1f} GiB "
            f"({100 * du.free / du.total:.0f}% free)"
        )
    except OSError as e:
        return f"unavailable ({e})"


def ubverify(*args, timeout=6 * 3600):
    return subprocess.run(
        [sys.executable, VERIFY_SCRIPT, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def run_verify(client):
    return ubverify("verify", "--client", client, "--min-age", "0", "--no-notify")


def discover_clients():
    try:
        return sorted(
            p.name
            for p in BACKUP_ROOT.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )
    except OSError:
        return []


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------- restore drill


def read_last_drill():
    try:
        return json.loads(LAST_DRILL.read_text())
    except Exception:
        return None


def write_last_drill(ok, detail):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_DRILL.write_text(
        json.dumps({"time": int(time.time()), "ok": bool(ok), "detail": detail})
    )


def do_drill():
    clients = discover_clients()
    ok_all, lines = True, []
    for c in clients:
        try:
            r = ubverify("drill", "--client", c, "--no-notify")
            ok = r.returncode == 0
            fails = [
                ln.strip() for ln in r.stdout.splitlines() if ln.startswith("FAIL")
            ]
            lines.append(f"{c}: " + ("OK" if ok else "FAILED"))
            lines += [f"  {f}" for f in fails[:4]]
            ok_all = ok_all and ok
        except Exception as e:
            ok_all = False
            lines.append(f"{c}: ERROR {type(e).__name__}: {e}")
    if not clients:
        write_last_drill(False, "no clients found")
        return
    write_last_drill(ok_all, "\n".join(lines[:20]))
    ntfy(
        "Monthly restore drill: " + ("OK" if ok_all else "FAILED"),
        "\n".join(lines[:12]) or "(no detail)",
        "low" if ok_all else "high",
        "white_check_mark" if ok_all else "warning",
    )
    log("restore drill finished: " + ("OK" if ok_all else "FAILED"))


def maybe_start_drill(state, now):
    global drill_thread
    if not DRILL_ENABLE:
        return
    if drill_thread is not None and drill_thread.is_alive():
        return
    last = read_last_drill()
    if last is None:
        due = True
    elif last.get("ok"):
        due = now - int(last.get("time", 0)) > DRILL_MAX_AGE_DAYS * 86400
    else:
        due = now - int(last.get("time", 0)) > 86400  # daily retry after failure
    if not due:
        return
    if now - state.get("drill_alert", 0) > 86400:
        state["drill_alert"] = now
        if last is None:
            log("no restore drill on record; starting one in background")
        elif not last.get("ok"):
            log("previous restore drill failed; retrying in background")
        else:
            log("restore drill overdue; starting in background")
    drill_thread = threading.Thread(target=do_drill, daemon=True)
    drill_thread.start()


# ---------------------------------------------------------------- polling


def poll_once(server, state):
    now = time.time()
    status = server.get_status_result().status
    try:
        usage = {u.name: u for u in server.get_usage_stats()}
    except Exception as e:
        log(f"usage unavailable: {e}")
        usage = {}
    cs = state.setdefault("clients", {})

    for c in status:
        name = c.name
        lb = num(c.lastbackup)
        lbi = num(c.lastbackup_image)
        prev = cs.get(name)
        if prev is None:
            cs[name] = {"lb": lb, "lbi": lbi, "stale_alert": 0.0}
            log(f"tracking client {name} (file={lb}, image={lbi})")
            continue

        if lb > prev["lb"]:
            prev["lb"] = lb
            u = usage.get(name)
            summary = [
                f"Host: {name}",
                f"File backup: {ts(lb)}",
                f"Stored backups for host: {getattr(u, 'files', '?')} file, "
                f"{getattr(u, 'images', '?')} image",
                f"Disk free: {disk_free()}",
            ]
            if bool(c.file_ok):
                r = run_verify(name)
                if r.returncode == 0:
                    ntfy(
                        f"Backup complete: {name}",
                        "\n".join(summary + ["Content verification: OK"]),
                        "low",
                        "white_check_mark,floppy_disk",
                    )
                else:
                    tail = (r.stdout + "\n" + r.stderr)[-700:].strip()
                    ntfy(
                        f"Backup verify FAILED: {name}",
                        "\n".join(summary + ["Content verification: FAILED", tail]),
                        "high",
                        "warning",
                    )
            else:
                ntfy(
                    f"Backup FAILED: {name}",
                    "\n".join(
                        summary + ["UrBackup reported errors for this file backup."]
                    ),
                    "high",
                    "warning",
                )

        if lbi > prev["lbi"]:
            prev["lbi"] = lbi
            u = usage.get(name)
            body = "\n".join(
                [
                    f"Host: {name}",
                    f"Image backup: {ts(lbi)}",
                    f"Stored backups for host: {getattr(u, 'files', '?')} file, "
                    f"{getattr(u, 'images', '?')} image",
                    f"Disk free: {disk_free()}",
                ]
            )
            if bool(c.image_ok):
                ntfy(
                    f"Image backup complete: {name}", body, "low", "white_check_mark,cd"
                )
            else:
                ntfy(
                    f"Image backup FAILED: {name}",
                    body + "\nUrBackup reported errors for this image backup.",
                    "high",
                    "warning",
                )

        if (
            lb
            and now - lb > STALE_DAYS * 86400
            and now - prev.get("stale_alert", 0) > 86400
        ):
            prev["stale_alert"] = now
            ntfy(
                f"Backup overdue: {name}",
                f"Last file backup: {ts(lb)} (threshold {STALE_DAYS} days).",
                "default",
                "hourglass",
            )

    maybe_start_drill(state, now)


def connect():
    from urbackup_api import urbackup_server_typed

    s = urbackup_server_typed(API_URL, API_USER, API_PASS)
    if not s.login():
        raise RuntimeError("UrBackup login failed (check URBACKUP_USER/URBACKUP_PASS)")
    return s


def main():
    try:
        import urbackup_api  # noqa: F401
    except ImportError:
        log("urbackup-server-web-api-wrapper is not installed")
        return 1
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log(
        f"starting: api={API_URL} poll={POLL}s topic_set={bool(os.environ.get('NTFY_TOPIC'))} "
        f"drill_enable={DRILL_ENABLE} drill_max_age_days={DRILL_MAX_AGE_DAYS}"
    )
    server, last_err_alert = None, 0.0
    while True:
        try:
            if server is None:
                server = connect()
                log("connected to UrBackup API")
            state = load_state()
            poll_once(server, state)
            save_state(state)
        except Exception as e:
            log(f"poll error: {type(e).__name__}: {e}")
            server = None
            if time.time() - last_err_alert > 6 * 3600:
                last_err_alert = time.time()
                ntfy(
                    "UrBackup notifier error",
                    f"{type(e).__name__}: {e}",
                    "high",
                    "warning",
                )
        time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
