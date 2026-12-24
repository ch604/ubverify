"""Dump real databases and drill them. Needs docker; skip with -m 'not docker'."""

import shutil

import pytest

import ubcommon as ub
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


def version_dump(major, sql):
    """A dump that only restores without errors into this Postgres version."""
    return (
        "DO $$ BEGIN ASSERT current_setting('server_version_num')::int / 10000 "
        f"= {major}, 'wrong server version'; END $$;\n{sql}\n"
    )


def test_test_image_overrides_the_default_image(backup):
    vchord = "ghcr.io/immich-app/postgres:19-vectorchord1.5.0"
    host = {
        "dumps": {
            "postgres": ["dumps/*.psql"],
            "path": "dumps",
            "immich-db": {"type": "postgres", "test_image": vchord},
        },
        "images": {"postgres": PG_IMAGE},
    }
    app, immich = (backup / f"dumps/{n}.{STAMP}.psql" for n in ("app-db", "immich-db"))
    app.write_text(version_dump(17, "CREATE TABLE t (i int);"))
    immich.write_text(
        version_dump(
            19,
            "CREATE EXTENSION vchord CASCADE;\n"
            "CREATE TABLE t (v vector(3));\n"
            "CREATE INDEX ON t USING vchordrq (v vector_l2_ops);",
        )
    )
    cfg = ub.host_cfg({"defaults": {}, "hosts": {"host-a": host}}, "host-a")
    checks = uv.Checks()
    uv.run_drill("host-a", backup, cfg, checks)
    assert not checks.failures()
    details = {c["name"]: c["detail"] for c in checks.items if "restore" in c["name"]}
    assert details == {
        f"postgres restore {immich.name}": f"1 table(s) after restore into {vchord}",
        f"postgres restore {app.name}": f"1 table(s) after restore into {PG_IMAGE}",
    }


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
