"""Dump real databases and drill them. Needs docker; skip with -m 'not docker'."""

import shutil

import pytest

import ubverify as uv

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not shutil.which("docker"), reason="docker not installed"),
]
PG_IMAGE = "postgres:17-alpine"
MY_IMAGE = "mariadb:11"
IMAGES = {"postgres": PG_IMAGE, "mariadb": MY_IMAGE}
STAMP = "2026-12-22T00:59:00+00:00"


def output(*args):
    r = uv.docker(*args)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture(scope="module")
def pg_source():
    ready = ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
    env = "POSTGRES_HOST_AUTH_METHOD=trust"
    with uv.drill_container("test-pg", PG_IMAGE, env, ready) as cname:
        psql = ("exec", cname, "psql", "-U", "postgres")
        output(*psql, "-c", "CREATE ROLE app", "-c", "CREATE DATABASE app OWNER app")
        output(*psql, "-d", "app", "-c", "CREATE TABLE t AS SELECT 1 AS i")
        output(*psql, "-d", "app", "-c", "ALTER TABLE t OWNER TO app")
        yield cname


def drill(backup, kind):
    checks = uv.Checks()
    cfg = {"images": IMAGES, "dumps": {kind: ["dumps/*"]}}
    uv.run_drill("host", backup, cfg, checks)
    return [c for c in checks.items if "restore" in c["name"]]


def test_pg_dumpall(backup, pg_source):
    path = backup / f"dumps/db.{STAMP}.psql"
    path.write_text(output("exec", pg_source, "pg_dumpall", "-U", "postgres"))
    checks = uv.Checks()
    uv.verify_backup(backup, {"dumps": {"postgres": ["dumps/*"]}}, checks)
    assert not checks.failures()
    (result,) = drill(backup, "postgres")
    assert result["status"] == "pass", result["detail"]

    path.write_text(path.read_text().replace("CREATE TABLE", "CREATE TALBE", 1))
    (result,) = drill(backup, "postgres")
    assert "syntax error" in result["detail"]


def test_pg_custom_format(backup, pg_source):
    output("exec", pg_source, "pg_dump", "-U", "postgres", "-Fc", "-f/tmp/d", "app")
    output("cp", f"{pg_source}:/tmp/d", str(backup / f"dumps/db.{STAMP}.dump"))
    (result,) = drill(backup, "postgres")
    assert result["status"] == "pass", result["detail"]


def test_mariadb(backup):
    ready = ["healthcheck.sh", "--connect", "--innodb_initialized"]
    env = "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD=1"
    with uv.drill_container("test-my", MY_IMAGE, env, ready) as cname:
        sql = "CREATE DATABASE app; CREATE TABLE app.t (i int)"
        output("exec", cname, "mariadb", "-e", sql)
        dump = output("exec", cname, "mariadb-dump", "--all-databases")
    (backup / f"dumps/db.{STAMP}.sql").write_text(dump)
    checks = uv.Checks()
    uv.verify_backup(backup, {"dumps": {"mariadb": ["dumps/*"]}}, checks)
    assert not checks.failures()
    (result,) = drill(backup, "mariadb")
    assert result["status"] == "pass", result["detail"]
