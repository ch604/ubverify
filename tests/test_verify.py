"""Test backup verification"""

import gzip
import json
import os
import random
import sqlite3
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import ubcommon as ub
import ubverify as uv

REPO = Path(__file__).parent.parent
STAMP = "2026-12-22T00:59:00+00:00"
PG_DUMP = b"""--
-- PostgreSQL database dump
--
CREATE TABLE t (i integer);
--
-- PostgreSQL database dump complete
--
"""


def verify(backup, kind, pattern="dumps/*", **cfg):
    checks = uv.Checks()
    uv.verify_backup(backup, {"dumps": {kind: [pattern]}, **cfg}, checks)
    return checks


def details(checks):
    return " | ".join(c["detail"] for c in checks.failures())


def server_dirs(monkeypatch, default_dirs):
    """Make the API report these default directories for every client."""
    api = uv.UrBackup(None)
    monkeypatch.setattr(api, "setting", lambda *_: default_dirs)
    monkeypatch.setattr(uv.UrBackup, "connect", lambda: api)


def sqlite_bytes(tmp_path):
    path = tmp_path / "source.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (i)")
    con.commit()
    con.close()
    return path.read_bytes()


@pytest.mark.parametrize("kind", ["postgres", "mariadb", "sqlite"])
def test_configured_dumps_that_match_nothing_fail(backup, kind):
    assert "no files matched" in details(verify(backup, kind))


def test_disabled_dumps_add_no_result(backup):
    checks = uv.Checks()
    uv.verify_backup(backup, {"dumps": {"postgres": []}}, checks)
    assert checks.items == []


@pytest.mark.parametrize("compress", [bytes, gzip.compress])
def test_complete_postgres_dump_passes(backup, compress):
    (backup / f"dumps/db.{STAMP}.psql").write_bytes(compress(PG_DUMP))
    checks = verify(backup, "postgres")
    assert checks.items and not checks.failures()


def test_truncated_postgres_dump_fails(backup):
    (backup / f"dumps/db.{STAMP}.psql").write_bytes(PG_DUMP[:80])
    assert "truncated" in details(verify(backup, "postgres"))


def test_truncated_pg_dumpall_fails_despite_inner_trailer(backup):
    dump = b"-- PostgreSQL database cluster dump\n" + PG_DUMP
    path = backup / f"dumps/db.{STAMP}.psql"
    path.write_bytes(dump)
    assert "truncated" in details(verify(backup, "postgres"))
    path.write_bytes(dump + b"-- PostgreSQL database cluster dump complete\n")
    assert not verify(backup, "postgres").failures()


def test_large_truncated_gzip_fails(backup):
    noise = random.Random(0).randbytes(3_000_000).hex().encode()
    data = gzip.compress(PG_DUMP[:60] + noise, 1)
    (backup / f"dumps/db.{STAMP}.psql.gz").write_bytes(data[: len(data) // 2])
    assert "truncated" in details(verify(backup, "postgres"))


def test_corrupt_gzip_is_a_failure_not_a_crash(backup):
    noise = random.Random(0).randbytes(300_000).hex().encode()
    data = bytearray(gzip.compress(b"-- MariaDB dump\nCREATE TABLE\n" + noise))
    data[200:260] = b"\xff" * 60
    (backup / f"dumps/db.{STAMP}.sql.gz").write_bytes(data)
    assert verify(backup, "mariadb").failures()


def test_gzipped_sqlite_database_passes(backup, tmp_path):
    data = gzip.compress(sqlite_bytes(tmp_path))
    (backup / f"dumps/db.{STAMP}.sqlite.gz").write_bytes(data)
    checks = verify(backup, "sqlite")
    assert checks.items and not checks.failures()


def test_gzipped_postgres_archive_is_decompressed(backup, tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "pg_restore"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\nfor f; do :; done\n[ "$(head -c5 "$f")" = PGDMP ] || exit 1\n'
        'echo "1; 1259 1 TABLE public t postgres"\n'
        'echo "2; 0 1 TABLE DATA public t postgres"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    (backup / f"dumps/db.{STAMP}.dump.gz").write_bytes(gzip.compress(b"PGDMP..."))
    (result,) = verify(backup, "postgres").items
    assert result["status"] == "pass"
    assert "1 table(s)" in result["detail"]


def test_missing_executable_is_reported():
    assert "CLI not found" in uv.run_cmd(["ubverify-no-such-command"]).stderr


def test_old_dump_fails_unless_allowed(backup):
    (backup / "dumps/db.2026-12-17T01:00:00+00:00.psql").write_bytes(PG_DUMP)
    assert "older than the backup" in details(verify(backup, "postgres"))
    assert not verify(backup, "postgres", dump_max_age_days=8).failures()


def test_dump_age_is_relative_to_the_backup(tmp_path):
    old = tmp_path / "200102-0100"
    (old / "dumps").mkdir(parents=True)
    (old / "dumps/db.2020-01-02T00:30:00+00:00.psql").write_bytes(PG_DUMP)
    assert not verify(old, "postgres").failures()


def test_min_age_zero_picks_the_new_backup(backup):
    previous = backup.parent / "261221-0100"
    previous.mkdir()
    os.utime(previous, (time.time() - 90000,) * 2)
    assert uv.pick_backup("host", "latest", 10) == previous
    assert uv.pick_backup("host", "latest", 0) == backup


def test_one_crashing_client_does_not_stop_the_rest(backup, tmp_path, monkeypatch):
    (backup.parent.parent / "a-host" / backup.name).mkdir(parents=True)

    def crash_first(root, _cfg, _checks):
        if root.parent.name == "a-host":
            raise RuntimeError("boom")

    monkeypatch.setattr(uv, "verify_backup", crash_first)
    manifest = tmp_path / "m.json"
    manifest.write_text("{}")
    assert uv.main(["--manifest", str(manifest), "verify"]) == 1
    reports = tmp_path / "report_dir"
    assert "boom" in (reports / "verify-a-host.xml").read_text()
    assert "boom" not in (reports / "verify-host.xml").read_text()


@pytest.mark.parametrize("sample", ["manifest.json.example", "hosts"])
def test_sample_manifests_are_valid(sample):
    manifest = ub.load_manifest(REPO / sample)
    for client in manifest["hosts"]:
        ub.host_cfg(manifest, client)


def test_manifest_rejects_bad_dump_age():
    with pytest.raises(ub.ManifestError):
        ub.host_cfg({"defaults": {"dump_max_age_days": 0}, "hosts": {}}, "host")


def test_sqlite_drill_rebuilds_text_dump(backup):
    sql = "BEGIN TRANSACTION;\nCREATE TABLE t (i);\nCOMMIT;\n"
    (backup / f"dumps/db.{STAMP}.sqlite").write_text(sql)
    (backup / "app.json").write_text(json.dumps({"a": 1}))
    checks = uv.Checks()
    cfg = {"configs": ["*.json"], "dumps": {"sqlite": ["dumps/*"]}}
    uv.run_drill("host", backup, cfg, checks)
    assert not checks.failures()
    assert {"configs valid", f"sqlite restore db.{STAMP}.sqlite"} <= {
        c["name"] for c in checks.items
    }


@pytest.mark.parametrize(
    "manifest, default_dirs, status",
    [
        ({}, "/dumps", "pass"),  # derived from the server
        ({}, "/missing", "fail"),
        ({}, None, "warn"),  # nothing on the server, nothing to fall back to
        ({"required": ["dumps/*"]}, None, "pass"),  # manifest fallback
        ({"required": []}, None, None),  # disabled on purpose
    ],
)
def test_required_from_server(
    backup, tmp_path, monkeypatch, manifest, default_dirs, status
):
    (backup / "dumps/file").write_text("x")
    monkeypatch.setattr(uv, "REQUIRED_FROM_SERVER", True)
    server_dirs(monkeypatch, default_dirs)
    results = []
    monkeypatch.setattr(
        uv.Checks, "junit", lambda self, *_, **__: results.extend(self.items)
    )
    path = tmp_path / "m.json"
    path.write_text(json.dumps({"defaults": manifest}))
    code = uv.main(["--manifest", str(path), "verify"])
    assert [c["status"] for c in results if "required" in c["name"]] == (
        [status] if status else []
    )
    assert code == (1 if status == "fail" else 0)


def test_flag_overrides_environment(backup, tmp_path, monkeypatch):
    monkeypatch.setattr(uv, "REQUIRED_FROM_SERVER", True)
    monkeypatch.setattr(uv.UrBackup, "connect", lambda: pytest.fail("API was used"))
    path = tmp_path / "m.json"
    path.write_text("{}")
    args = ["--manifest", str(path), "--no-required-from-server", "verify"]
    assert uv.main(args) == 0


NGINX_SITE = r"""# don't trip over this
server {
    listen 443 ssl;
    http2 on;
    location ~ ^/x{2}$ { return 200 "a;b}"; }
    location /lua { content_by_lua_block { ngx.say("}") -- don't
    } }
    include /etc/nginx/snippets/missing.conf;
    some_third_party_module on;
}
"""


def nginx_failures(backup, content):
    path = backup / "sites-available" / "default"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    checks = uv.Checks()
    uv.check_configs(backup, {"nginx_configs": ["sites-available/*"]}, checks, "c")
    assert [c["name"] for c in checks.items] == ["nginx configs valid"]
    return details(checks)


@pytest.mark.parametrize(
    "content",
    [
        NGINX_SITE,
        "proxy_set_header Host $host;\n",
        "events {}\nhttp { include mime.types; }\n",
        "# only a comment\n",
        b"# caf\xe9\nserver { listen 80; }\n",
    ],
)
def test_valid_nginx_files_pass(backup, content):
    assert nginx_failures(backup, content) == ""


@pytest.mark.parametrize(
    "content, error",
    [
        (NGINX_SITE[:120], "unexpected end of file"),
        ("server { listen 80; } }\n", 'unexpected "}" on line 1'),
        ('server { return 200 "abc; }\n', "unexpected end of file"),
        ("server { listen 80; }\nadd_header X", "unterminated directive"),
        ("server { listen 80; }\n" + "\0" * 5000, "NUL"),
        ("", "empty"),
    ],
)
def test_broken_nginx_files_fail(backup, content, error):
    assert error in nginx_failures(backup, content)


def test_nginx_globs_that_match_nothing_fail(backup):
    checks = uv.Checks()
    uv.check_configs(backup, {"nginx_configs": ["nginx/*"]}, checks, "c")
    assert details(checks) == "no files matched"


def test_drill_restores_and_parses_nginx_files(backup, tmp_path):
    (backup / "nginx.conf").write_text("events {}\n")
    checks = uv.Checks()
    uv.run_drill("host", backup, {"nginx_configs": ["nginx.conf"]}, checks)
    assert not checks.failures()
    assert "nginx configs valid" in {c["name"] for c in checks.items}


@pytest.mark.parametrize(
    "name, good, bad",
    [
        ("a.json", '{"a": 1}', '{"a": 1'),
        ("a.toml", "a = 1\n", "a = \n"),
        ("a.ini", "[s]\na = 1\n", "a = 1\n"),
        ("a.CFG", "[s]\na = 1\n", "[s\n"),
        ("a.yaml", "a: 1\n---\nb: 2\n", "a: [1\n"),
        ("a.yml", "a: 1\n", "a: b: c\n"),
        ("a.xml", "<a><b/></a>", "<a><b></a>"),
    ],
)
def test_config_formats(tmp_path, name, good, bad):
    path = tmp_path / name
    path.write_text(good)
    assert uv.parse_config(path) is None
    path.write_text(bad)
    assert uv.parse_config(path)
    path.write_bytes(good.encode() + b"\0")
    assert "binary" in uv.parse_config(path)


def test_configs(backup):
    (backup / "ok.json").write_text("{}")
    (backup / "notes.conf").write_text("{ not parsed")
    checks = uv.Checks()
    uv.check_configs(backup, {"configs": ["*.json", "*.conf"]}, checks, "c")
    assert not checks.failures()
    (backup / "empty.conf").touch()
    (backup / "bad.json").write_text("{")
    uv.check_configs(backup, {"configs": ["*.json", "*.conf"]}, checks, "c")
    assert "empty.conf: empty" in details(checks)
    assert "bad.json: JSONDecodeError" in details(checks)


def test_flat_files(backup):
    path = backup / "upload"
    path.write_text("x")
    checks = uv.Checks()
    uv.check_flat(backup, ["upload"], checks, "f", max_age_days=1)
    assert [c["status"] for c in checks.items] == ["pass", "pass"]

    os.utime(path, (time.time() - 5 * 86400,) * 2)
    checks = uv.Checks()
    uv.check_flat(backup, ["upload"], checks, "f", max_age_days=1)
    assert [c["status"] for c in checks.items] == ["pass", "warn"]

    path.write_bytes(b"")
    checks = uv.Checks()
    uv.check_flat(backup, ["upload"], checks, "f")
    uv.check_flat(backup, ["missing"], checks, "f")
    assert len(checks.failures()) == 2


def test_mariadb_dump(backup):
    path = backup / f"dumps/db.{STAMP}.sql"
    dump = b"-- MariaDB dump 10.19\nCREATE TABLE t (i int);\n-- Dump completed\n"
    path.write_bytes(dump)
    assert not verify(backup, "mariadb").failures()
    path.write_bytes(dump[:45])
    assert "trailer=False" in details(verify(backup, "mariadb"))


@pytest.mark.parametrize("kind", ["postgres", "mariadb", "sqlite"])
def test_empty_dump_fails(backup, kind):
    (backup / f"dumps/db.{STAMP}.dump").touch()
    assert verify(backup, kind).failures()


@pytest.mark.parametrize("table, ok", [("CREATE TABLE t (i);", True), ("", False)])
def test_sqlite_drill_accepts_planner_statistics(backup, table, ok):
    """Dumps fill sqlite_stat4 without creating it; it does not count as a table."""
    text = (
        f"BEGIN TRANSACTION;\n{table}\nANALYZE sqlite_schema;\n"
        "INSERT INTO sqlite_stat1 VALUES('t','i','5 1');\n"
        "INSERT INTO sqlite_stat4 VALUES('t','i','1','0','0',X'0201');\nCOMMIT;\n"
    )
    (backup / f"dumps/db.{STAMP}.sqlite").write_text(text)
    checks = uv.Checks()
    uv.run_drill("host", backup, {"dumps": {"sqlite": ["dumps/*"]}}, checks)
    assert details(checks) == ("" if ok else "integrity=ok, tables=0")


def test_sqlite_dump_that_ended_in_an_error_fails(backup):
    text = "BEGIN;\nCREATE TABLE t (i);\nROLLBACK; -- due to errors\n"
    (backup / f"dumps/db.{STAMP}.sqlite").write_text(text)
    assert "truncated" in details(verify(backup, "sqlite"))


def test_scan_limit_is_mentioned_when_no_table_is_found(backup, monkeypatch):
    (backup / f"dumps/db.{STAMP}.psql").write_bytes(b"x" * 2**21 + PG_DUMP)
    monkeypatch.setattr(ub, "SCAN_LIMIT", 2**20)
    assert "SCAN_LIMIT_MB=0" in details(verify(backup, "postgres"))
    monkeypatch.setattr(ub, "SCAN_LIMIT", 0)
    assert not verify(backup, "postgres").failures()


def run_main(tmp_path, manifest, *args):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    return uv.main(["--manifest", str(path), *args])


def test_exit_status_and_report(backup, tmp_path):
    assert run_main(tmp_path, {}, "verify") == 0
    manifest = {"defaults": {"required": ["missing"]}}
    assert run_main(tmp_path, manifest, "--client", "host", "verify") == 1
    suite = ET.parse(tmp_path / "report_dir/verify-host.xml").getroot()
    assert suite.get("name") == "ubverify.host"
    assert suite.get("failures") == "1"
    assert suite.find("testcase/failure") is not None
    assert run_main(tmp_path, {"typo": {}}, "verify") == 2


def test_client_without_backups_fails(backup, tmp_path):
    assert run_main(tmp_path, {}, "--client", "unknown", "verify") == 1


def test_pick_oldest(backup):
    (backup.parent / "250101-0100").mkdir()
    (backup.parent / "current").symlink_to(backup)
    assert uv.pick_backup("host", "oldest").name == "250101-0100"


def test_print_config(backup, tmp_path, monkeypatch, capsys):
    manifest = {"defaults": {"max_age_days": 3}, "hosts": {"host": {"configs": []}}}
    assert run_main(tmp_path, manifest, "print-config") == 0
    out = capsys.readouterr().out
    assert out.startswith("# host\n")
    assert json.loads(out.split("\n", 1)[1]) == {"max_age_days": 3, "configs": []}

    server_dirs(monkeypatch, "/dumps")
    args = ("--required-from-server", "print-config")
    assert run_main(tmp_path, manifest, *args) == 0
    assert '"dumps/**/*"' in capsys.readouterr().out


@pytest.mark.parametrize("keep", [True, False])
def test_drill_workdir(backup, tmp_path, keep):
    (backup / "file").write_text("content")
    args = ["drill", *(["--keep-workdir"] if keep else [])]
    assert run_main(tmp_path, {"defaults": {"flat_files": ["file"]}}, *args) == 0
    copy = tmp_path / "drill_dir" / "host-261222-0100" / "restored" / "file"
    assert copy.exists() is keep


class FakeDocker:
    """Stand-in for run_cmd: succeeds unless a word in `failures` is in the command."""

    def __init__(self, output="1", **failures):
        self.output, self.failures, self.commands = output, failures, []

    def __call__(self, cmd, stdin=None):
        self.commands.append(cmd)
        for word, stderr in self.failures.items():
            if word in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", stderr)
        return subprocess.CompletedProcess(cmd, 0, self.output, "")


@pytest.mark.parametrize(
    "kind, failures, error",
    [
        ("postgres", {}, None),
        ("mariadb", {}, None),
        ("postgres", {"run": "no such image"}, "no such image"),
        ("postgres", {"psql": "FATAL: broken"}, "FATAL: broken"),
        ("mariadb", {"mariadb": "ERROR 1064"}, "ERROR 1064"),
    ],
)
def test_drill_always_removes_its_containers(
    backup, monkeypatch, kind, failures, error
):
    docker = FakeDocker(**failures)
    monkeypatch.setattr(uv, "run_cmd", docker)
    (backup / f"dumps/db.{STAMP}.sql").write_bytes(PG_DUMP)
    checks = uv.Checks()
    uv.run_drill("host", backup, {"dumps": {kind: ["dumps/*"]}}, checks)
    assert details(checks) == (error or "")
    run, *_, remove = docker.commands
    assert "--network=none" in run
    assert remove == ["docker", "rm", "-f", "-v", run[run.index("--name") + 1]]


def test_drill_fails_when_nothing_was_restored(backup, monkeypatch):
    monkeypatch.setattr(uv, "run_cmd", FakeDocker(output="0"))
    (backup / f"dumps/db.{STAMP}.sql").write_bytes(PG_DUMP)
    checks = uv.Checks()
    uv.run_drill("host", backup, {"dumps": {"mariadb": ["dumps/*"]}}, checks)
    assert details(checks).startswith("0 table(s)")


def write_dumps(backup, *names, stamp=STAMP):
    for name in names:
        (backup / f"dumps/{name}.{stamp}.psql").write_bytes(PG_DUMP)


def test_only_named_dumps_are_checked(backup):
    write_dumps(backup, "app", "special-db", "app-old")
    write_dumps(backup, "app", "removed", stamp="2020-01-01T00:00:00+00:00")
    dumps = {
        "path": "dumps/",
        "app": {"type": "postgres"},
        "special": {"type": "postgres", "prefix": "special-db"},
        "inherited": None,
    }
    checks = uv.Checks()
    uv.verify_backup(backup, {"dumps": dumps}, checks)
    assert [(c["name"], c["status"]) for c in checks.items] == [
        (f"postgres app.{STAMP}.psql", "pass"),
        (f"postgres special-db.{STAMP}.psql", "pass"),
    ]


def test_named_database_without_a_dump_fails(backup):
    write_dumps(backup, "app-old")
    dumps = {"path": "dumps", "app": {"type": "postgres"}}
    checks = uv.Checks()
    uv.verify_backup(backup, {"dumps": dumps}, checks)
    assert "no app.<timestamp>.* in dumps; names found: app-old" in details(checks)


def test_drill_images_of_named_and_other_dumps(backup, monkeypatch):
    docker = FakeDocker()
    monkeypatch.setattr(uv, "run_cmd", docker)
    write_dumps(backup, "app", "immich", "other")
    manifest = {
        "defaults": {"images": {"postgres": "pg:16"}, "dumps": {"path": "dumps"}},
        "hosts": {
            "host": {
                "dumps": {
                    "app": {"type": "postgres"},
                    "immich": {"type": "postgres", "test_image": "vchord:19"},
                    "postgres": ["dumps/*"],
                }
            }
        },
    }
    checks = uv.Checks()
    uv.run_drill("host", backup, ub.host_cfg(manifest, "host"), checks)
    assert not checks.failures()
    started = [cmd[-1] for cmd in docker.commands if cmd[1] == "run"]
    assert started == ["pg:16", "vchord:19", "pg:16"]
    restored = [c["name"].split()[-1] for c in checks.items if "restore" in c["name"]]
    assert restored == [f"{n}.{STAMP}.psql" for n in ("app", "immich", "other")]


def test_expected_postgres_restore_errors_are_ignored():
    ignored = (
        'ERROR:  role "postgres" already exists\n'
        'ERROR:  role "app" does not exist\n'
        'ERROR:  database "app" does not exist\n'
        "ERROR:  current user cannot be dropped\n"
        "NOTICE:  nothing\n"
    )
    real = 'ERROR:  extension "vector" is not available'
    assert uv.pg_restore_errors(ignored + real) == [real]
