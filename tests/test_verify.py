"""Test backup verification"""

import gzip
import json
import os
import random
import sqlite3
import time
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
