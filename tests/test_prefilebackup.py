"""Run urbackup_prefilebackup with a stub docker command."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import ubcommon as ub

SCRIPT = Path(__file__).parent.parent / "urbackup_prefilebackup"


def run(
    tmp_path,
    containers="",
    args="",
    docker_exit=0,
    running="true",
    inventory=True,
    **config,
):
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
        "/home/restore-inventory": str(tmp_path / "inventory") if inventory else "",
        "/usr/local/etc/urbackup/restore.template.json": str(tmp_path / "template"),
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


def test_inventory_is_private_and_the_template_wins(tmp_path):
    (tmp_path / "template").write_text('{"hardware": "proxmox-vm", "stacks": []}')
    run(tmp_path, SERVICE_ACCOUNTS="root")
    inventory = tmp_path / "inventory"
    restore = json.loads((inventory / "restore.json").read_text())
    assert restore["hardware"] == "proxmox-vm"
    assert restore["stacks"] == []
    assert restore["hostname"]
    assert restore["distro"]
    users = json.loads((inventory / "users.json").read_text())
    assert "root" in [u["name"] for u in users["service"]]
    assert {"name": "root", "gid": 0} in users["groups"]
    for path in inventory.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600, path.name


def test_failed_collection_leaves_no_stale_file(tmp_path):
    (tmp_path / "inventory").mkdir()
    (tmp_path / "inventory" / "restore.json").write_text("{}")
    (tmp_path / "template").write_text("not json")
    run(tmp_path, docker_exit=1)
    names = [p.name for p in (tmp_path / "inventory").iterdir()]
    assert "restore.json" not in names
    assert "docker.txt" not in names
    assert "users.json" in names


def test_inventory_can_be_disabled(tmp_path):
    run(tmp_path, inventory=False)
    assert not (tmp_path / "inventory").exists()


def shell_function(name):
    return re.search(
        rf"^{name}\(\) \{{\n.*?^\}}\n", SCRIPT.read_text(), re.MULTILINE | re.DOTALL
    )[0]


def list_packages(tmp_path, **stubs):
    """Run inventory_packages with only the stubbed package managers on PATH."""
    for tool in ("sed", "sort", "timeout"):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    for name, body in stubs.items():
        stub = tmp_path / name.replace("_", "-")
        stub.write_text(f"#!/bin/bash\n{body}\n")
        stub.chmod(0o755)
    script = shell_function("inventory_packages") + "\ninventory_packages"
    return subprocess.run(
        [shutil.which("bash"), "-c", script],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()


def test_apt_packages(tmp_path):
    packages = list_packages(
        tmp_path,
        apt_mark="[[ $1 == showmanual ]] && printf 'zsh\\nbash\\n'",
        dnf="echo wrong-manager",
    )
    assert packages == ["bash", "zsh"]


def test_dnf_packages(tmp_path):
    packages = list_packages(tmp_path, dnf="printf 'zsh\\n\\nbash\\n\\nbash\\n'")
    assert packages == ["bash", "zsh"]


def test_yum_packages_are_the_ones_asked_for(tmp_path):
    for package, reason in (
        ("a/0a1b-audit-libs-2.8.5-4.el7-x86_64", "dep"),
        ("b/2c3d-bind-utils-9.11.4-26.P2.el7-x86_64", "user"),
        ("t/4e5f-tree-1.6.0-10.el7-x86_64", "user"),
    ):
        (tmp_path / package).mkdir(parents=True)
        (tmp_path / package / "reason").write_text(reason)
    script = shell_function("yum_user_packages") + '\nyum_user_packages "$1"'
    out = subprocess.run(
        ["bash", "-c", script, "bash", tmp_path],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.split() == ["bind-utils", "tree"]


def test_containers_are_listed_with_their_compose_labels(tmp_path):
    stub = tmp_path / "docker"
    stub.write_text(
        "#!/bin/bash\n[[ $1 == ps ]] && { echo aaa; echo bbb; exit; }\n"
        "printf '<%s>' \"$@\"\necho\necho /web\n"
    )
    stub.chmod(0o755)
    script = shell_function("list_containers") + "\nlist_containers"
    out = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' in out
    assert "><aaa><bbb>" in out
    assert out.endswith("\nweb\n")  # docker starts names with a slash
