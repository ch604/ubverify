"""Test ntfy alerts"""

import time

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
