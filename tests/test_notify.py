"""Test ntfy alerts"""

import time
import types

import pytest

import ubnotify as un


class Server:
    """An UrBackup API session with a single client."""

    def __init__(self, no_images=False, **status):
        self.no_images = no_images
        self.status = {"name": "host", "file_ok": True, "image_ok": True, **status}

    def clients(self):
        return [self.status]

    def usage(self):
        return {}

    def images_enabled(self, _client):
        return None if self.no_images is None else not self.no_images


@pytest.fixture
def sent(monkeypatch):
    titles = []
    monkeypatch.setattr(un.ub, "ntfy", lambda title, *a, **k: titles.append(title))
    return titles


@pytest.fixture
def verified(monkeypatch):
    calls = []
    monkeypatch.setattr(
        un, "run_ubverify", lambda *args: calls.append(args) or (True, "ok")
    )
    return calls


@pytest.fixture(autouse=True)
def state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(un, "STATE_FILE", tmp_path / "notifier.json")


NOW = int(time.time())


def seen(file=NOW - 9, image=NOW - 9):
    return {"clients": {"host": {"lastbackup": file, "lastbackup_image": image}}}


@pytest.mark.parametrize("no_images", [False, True, None])
def test_clean_backup_is_verified_whatever_the_image_setting(sent, verified, no_images):
    srv = Server(no_images, lastbackup=NOW, lastbackup_image=NOW)
    un.poll_once(srv, seen())
    assert sent == ["Backup complete: host"]
    assert verified == [("host", "verify", "--min-age", "0")]


@pytest.mark.parametrize("no_images", [False, None])
def test_image_failure_alerts_and_still_verifies_files(sent, verified, no_images):
    srv = Server(no_images, lastbackup=NOW, lastbackup_image=NOW, image_ok=False)
    un.poll_once(srv, seen())
    assert sent == ["Image backup failed: host", "Backup complete: host"]


def test_image_status_is_ignored_when_images_are_disabled(sent, verified):
    srv = Server(True, lastbackup=NOW, lastbackup_image=NOW, image_ok=False)
    un.poll_once(srv, seen())
    assert sent == ["Backup complete: host"]


def test_file_failure_alerts_without_verifying(sent, verified):
    un.poll_once(Server(lastbackup=NOW, file_ok=False), seen())
    assert sent == ["Backup failed: host"]
    assert not verified


def test_first_run_seeds_quietly_then_notifies(sent, verified):
    state = {}
    un.poll_once(Server(lastbackup=NOW - 9), state)
    assert sent == [] and verified == []
    un.poll_once(Server(lastbackup=NOW), state)
    assert sent == ["Backup complete: host"]


def test_stale_client_alerts_once(sent, verified):
    old = NOW - 10 * 86400
    state = seen(old, 0)
    for _ in range(2):
        un.poll_once(Server(lastbackup=old, lastbackup_image=0), state)
    assert sent == ["Client stale: host"]


def test_poll_does_not_overwrite_a_finished_drill():
    un.save_state({"last_drill_attempt": 1})
    state = un.load_state()
    un.update_drill_state(last_drill=2, last_drill_attempt=2)
    state["clients"] = {}
    un.save_poll_state(state)
    assert un.load_state() == {"clients": {}, "last_drill": 2, "last_drill_attempt": 2}


def test_child_is_silent_and_failures_are_summarised(monkeypatch, tmp_path):
    script = tmp_path / "ubverify.py"
    script.write_text(
        "import os, sys\n"
        "assert os.environ['NTFY_TOPIC'] == ''\n"
        "print('[t] FAIL [dumps] db: truncated')\n"
        "print('[t] done: 1 client(s) with failures')\n"
        "sys.exit(1)\n"
    )
    monkeypatch.setattr(un, "UBVERIFY", script)
    monkeypatch.setenv("NTFY_TOPIC", "topic")
    assert un.run_ubverify("host", "drill") == (False, "[dumps] db: truncated")


def test_child_warnings_reach_the_daemon_log(monkeypatch, tmp_path, capsys):
    script = tmp_path / "ubverify.py"
    script.write_text("print('[t] WARN [structure] required list: none')\n")
    monkeypatch.setattr(un, "UBVERIFY", script)
    assert un.run_ubverify("host", "verify") == (True, "ok")
    assert (
        "verify host: WARN [structure] required list: none" in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "size, text",
    [
        (0, "0.0 MiB"),
        (512 * 2**20, "512.0 MiB"),
        (2**30, "1.0 GiB"),
        (2**40 - 1, "1.0 TiB"),  # not "1024.0 GiB"
        (3.64 * 2**40, "3.6 TiB"),
        (2.5 * 2**50, "2.5 PiB"),
        (2000 * 2**50, "2000.0 PiB"),
    ],
)
def test_format_size_picks_the_largest_fitting_unit(size, text):
    assert un.format_size(size) == text


def test_disk_free_scales_free_and_total_separately(monkeypatch):
    usage = un.shutil._ntuple_diskusage(4 * 2**40, 3 * 2**40, 2**39)
    monkeypatch.setattr(un.shutil, "disk_usage", lambda _path: usage)
    assert un.disk_free() == "512.0 GiB free of 4.0 TiB (12%)"


def test_unchanged_backup_is_not_verified_again(sent, verified):
    un.poll_once(Server(lastbackup=NOW, lastbackup_image=0), seen(NOW, 0))
    assert sent == [] and verified == []


def test_failed_verification_alerts_with_details(monkeypatch):
    messages = []
    monkeypatch.setattr(un.ub, "ntfy", lambda *a, **k: messages.append((a, k)))
    monkeypatch.setattr(un, "run_ubverify", lambda *_: (False, "db: truncated"))
    un.poll_once(Server(lastbackup=NOW), seen())
    (((title, body, priority), _),) = messages
    assert title == "Backup verification FAILED: host"
    assert "db: truncated" in body
    assert priority == "high"


def test_stale_alert_resets_after_a_new_backup(sent, verified):
    old = NOW - 10 * 86400
    state = {**seen(old, 0), "stale_host": True}
    un.poll_once(Server(lastbackup=NOW, lastbackup_image=0), state)
    assert "stale_host" not in state


def test_recent_image_only_counts_when_images_are_enabled(sent, verified):
    old = NOW - 10 * 86400
    status = {"lastbackup": old, "lastbackup_image": NOW}
    un.poll_once(Server(False, **status), seen(old, NOW))
    assert sent == []
    un.poll_once(Server(True, **status), seen(old, NOW))
    assert sent == ["Client stale: host"]


def test_missing_status_leaves_state_alone():
    class Down:
        def clients(self):
            return None

    state = {}
    assert un.poll_once(Down(), state) is False
    assert state == {}


def test_unreadable_state_file_starts_fresh():
    assert un.load_state() == {}
    un.STATE_FILE.write_text("{")
    assert un.load_state() == {}


def test_usage_summary():
    usage = {"name": "host", "used": 3 * 2**30, "files": 2**30, "images": 0}
    assert un.usage_summary(usage) == "Total used space 3.0 GiB, 1.0 GiB of files"
    assert un.usage_summary(None) == "usage: unavailable"


def test_disk_free_without_the_path(monkeypatch):
    monkeypatch.setattr(un, "FREE_SPACE_PATH", "/no/such/path")
    assert un.disk_free().startswith("disk info unavailable")


def test_drill_schedule():
    day = 86400
    assert un.drill_due({})
    assert un.drill_due({"last_drill": NOW - 36 * day})
    assert not un.drill_due({"last_drill": NOW - 34 * day})
    assert not un.drill_retry_blocked({})
    assert un.drill_retry_blocked({"last_drill_attempt": NOW - 3600})
    assert not un.drill_retry_blocked({"last_drill_attempt": NOW - 2 * day})


@pytest.mark.parametrize("failing", [None, "b"])
def test_monthly_drill_sends_one_summary(sent, monkeypatch, failing):
    monkeypatch.setattr(un.ub, "discover_clients", lambda: ["a", "b"])
    monkeypatch.setattr(
        un, "run_ubverify", lambda client, _mode: (client != failing, "detail")
    )
    un.run_monthly_drill()
    state = un.load_state()
    assert sent == ["Restore drill FAILED" if failing else "Restore drill OK"]
    assert ("last_drill" in state) is (failing is None)
    assert un.drill_retry_blocked(state)
    assert un._drill_running is False


class Stop(Exception):
    pass


def run_daemon(monkeypatch, tmp_path, server, polls, step):
    """Run main() for a number of polls, `step` seconds apart."""
    clock = {"now": float(NOW), "polls": 0}

    def sleep(_seconds):
        clock["now"] += step
        clock["polls"] += 1
        if clock["polls"] == polls:
            raise Stop

    fake = types.SimpleNamespace(time=lambda: clock["now"], sleep=sleep)
    monkeypatch.setattr(un, "time", fake)
    monkeypatch.setattr(un.ub, "STATE_DIR", tmp_path)
    monkeypatch.setattr(un.ub.UrBackup, "connect", lambda: server)
    with pytest.raises(Stop):
        un.main()


def test_daemon_alerts_once_when_the_api_stays_down(sent, monkeypatch, tmp_path):
    run_daemon(monkeypatch, tmp_path, None, polls=2, step=4 * 3600)
    assert sent == []
    run_daemon(monkeypatch, tmp_path, None, polls=6, step=4 * 3600)
    assert sent == ["UrBackup API unreachable"]


def test_daemon_saves_state_and_survives_poll_errors(
    sent, verified, monkeypatch, tmp_path
):
    run_daemon(monkeypatch, tmp_path, Server(lastbackup=NOW), polls=1, step=1)
    assert un.load_state()["clients"]["host"]["lastbackup"] == NOW
    run_daemon(monkeypatch, tmp_path, object(), polls=2, step=1)
    assert un.load_state()["clients"]["host"]["lastbackup"] == NOW


@pytest.mark.parametrize(
    "enabled, last_drill, starts", [(True, 0, 1), (True, NOW, 0), (False, 0, 0)]
)
def test_daemon_starts_a_due_drill(monkeypatch, tmp_path, enabled, last_drill, starts):
    started = []
    un.save_state({"last_drill": last_drill})
    monkeypatch.setattr(un, "DRILL_ENABLE", enabled)
    monkeypatch.setattr(
        un.threading,
        "Thread",
        lambda **_: types.SimpleNamespace(start=lambda: started.append(1)),
    )
    run_daemon(monkeypatch, tmp_path, None, polls=1, step=1)
    assert len(started) == starts
