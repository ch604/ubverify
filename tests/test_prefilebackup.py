"""Run urbackup_prefilebackup with a stub docker command."""

import subprocess
from pathlib import Path

import ubcommon as ub

SCRIPT = Path(__file__).parent.parent / "urbackup_prefilebackup"


def run(tmp_path, containers="", args="", docker_exit=0, running="true", **config):
    dumps = tmp_path / "db.backups"  # the dot is deliberate
    dumps.mkdir(exist_ok=True)
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(
        "#!/bin/bash\n[[ $1 == container ]] && { echo " + running + "; exit; }\n"
        f"printf '<%s>' \"$@\"\nexit {docker_exit}\n"
    )
    stub.chmod(0o755)
    text = SCRIPT.read_text()
    for old, new in {
        "PGSQL_CONTAINERS=()": f"PGSQL_CONTAINERS=({containers})",
        "declare -A PGSQL_ARGS": f"declare -A PGSQL_ARGS\n{args}",
        "/home/db-backups": str(dumps),
        **{f"{name}=()": f"{name}=({value})" for name, value in config.items()},
    }.items():
        assert text.count(old) == 1
        text = text.replace(old, new)
    env = {"PATH": f"{stub.parent}:/usr/bin:/bin"}
    subprocess.run(["bash", "-c", text], env=env, check=True)
    return dumps


def test_arguments_are_split_and_optional(tmp_path):
    dumps = run(tmp_path, "app other", 'PGSQL_ARGS["other"]="-U immich"')
    (app,) = dumps.glob("app.*.psql.gz")
    (other,) = dumps.glob("other.*.psql.gz")
    assert ub.read_head(app) == b"<exec><-i><app><pg_dumpall>"
    assert ub.read_head(other) == b"<exec><-i><other><pg_dumpall><-U><immich>"


def test_failed_dump_is_removed(tmp_path):
    assert list(run(tmp_path, "app", docker_exit=1).iterdir()) == []


def test_rotation_only_touches_the_same_name_and_type(tmp_path):
    dumps = tmp_path / "db.backups"
    dumps.mkdir()
    for name, ext in (("app", "psql.gz"), ("app", "sql.gz"), ("app-db", "psql.gz")):
        for day in range(1, 7):
            (dumps / f"{name}.2026-01-0{day}T00:00:00+00:00.{ext}").touch()
    run(tmp_path, "app")
    kept = sorted(p.name for p in dumps.glob("app.*.psql.gz"))
    assert len(kept) == 5
    assert kept[0].startswith("app.2026-01-03")
    assert len(list(dumps.glob("app.*.sql.gz"))) == 6
    assert len(list(dumps.glob("app-db.*"))) == 6


def test_stopped_container_is_skipped(tmp_path):
    dumps = run(tmp_path, "app", running="false", MARIADB_CONTAINERS="db")
    assert list(dumps.iterdir()) == []


def test_mariadb_dump(tmp_path):
    (dump,) = run(tmp_path, MARIADB_CONTAINERS="db").glob("db.*.sql.gz")
    assert ub.is_gzip(dump)  # the readers below accept plain files too
    assert ub.read_head(dump) == b"<exec><-i><db><mariadb-dump><--all-databases>"
    assert dump.stat().st_mode & 0o777 == 0o600


def test_sqlite_dump_mounts_the_folder(tmp_path):
    dumps = run(tmp_path, SQLITE_PATHS='"/opt/my app/abs.sqlite"')
    (dump,) = dumps.glob("_opt_my app_abs_sqlite.*.sqlite.gz")
    # the folder, not the file: recent writes are in the -wal file next to it
    assert ub.contains(dump, b"<type=bind,source=/opt/my app,target=/db>")
    assert ub.contains(dump, b"<sqlite3><-readonly>")
    assert ub.read_tail(dump).endswith(b"</db/abs.sqlite><.dump>")


def test_failed_sqlite_dump_keeps_older_dumps(tmp_path):
    dumps = tmp_path / "db.backups"
    dumps.mkdir()
    for day in range(1, 7):
        (dumps / f"_a_db.2026-01-0{day}T00:00:00+00:00.sqlite.gz").touch()
    run(tmp_path, SQLITE_PATHS="/a.db", docker_exit=1)
    assert len(list(dumps.iterdir())) == 6
