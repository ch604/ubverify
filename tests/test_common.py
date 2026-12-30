"""Manifest loading, server path derivation, API access and ntfy publishing."""

import re
from email.header import decode_header, make_header
from pathlib import Path

import pytest

import ubcommon as ub

REPO = Path(__file__).parent.parent
WIKI = REPO / "wiki"


def wiki_page(name):
    return (WIKI / f"{name}.md").read_text()


@pytest.mark.parametrize(
    "pattern", ["opt/**/*", "etc/*.conf", "**/*.conf", "a file", "x"]
)
def test_valid_patterns(pattern):
    assert ub.pattern_errors(pattern) == []


@pytest.mark.parametrize(
    "pattern, error",
    [
        ("", "empty"),
        (" opt/*", "surrounding whitespace"),
        ("/opt/*", "write 'opt/*'"),
        ("opt\\app", "backslashes not allowed"),
        ("C:/data/*", "drive prefixes"),
        ("opt/../etc/*", "'..' segments"),
        ("**", "/**/*"),
        ("opt/**", "/**/*"),
        ("opt/**/", "/**/*"),
    ],
)
def test_invalid_patterns(pattern, error):
    assert error in " ".join(ub.pattern_errors(pattern))


@pytest.mark.parametrize(
    "section, error",
    [
        ({"flatfiles": []}, "flatfiles: unknown key"),
        ({"max_age_days": 0}, "max_age_days: must be a positive number"),
        ({"max_age_days": True}, "max_age_days: must be a positive number"),
        ({"dump_max_age_days": "2"}, "dump_max_age_days: must be a positive number"),
        ({"required": "opt/**/*"}, "required: must be a JSON array"),
        ({"configs": [1]}, "configs: must be a JSON array"),
        ({"nginx_configs": ["/etc/nginx/*"]}, "nginx_configs: pattern"),
        ({"dumps": []}, "dumps: must be an object"),
        ({"dumps": {"mysql": []}}, "dumps.mysql: unknown key"),
        ({"dumps": {"sqlite": None}}, "dumps.sqlite: must be a JSON array"),
        ({"dumps": {"sqlite": ["/x"]}}, "dumps.sqlite: pattern"),
        ({"images": "postgres:17"}, "images: must be an object"),
        ({"images": {"sqlite": "x"}}, "images.sqlite: unknown key"),
        ({"images": {"postgres": " "}}, "non-empty image name"),
        ({"dumps": {"path": "/x"}}, "dumps.path: pattern '/x'"),
        ({"dumps": {"path": "x/*"}}, "dumps.path: 'x/*': wildcards"),
        ({"dumps": {"path": ["x"]}}, "dumps.path: must be a directory"),
        ({"dumps": {"app": "postgres"}}, "dumps.app: unknown key"),
        ({"dumps": {"app": {}}}, "dumps.app: type: must be one of"),
        ({"dumps": {"app": {"type": ["x"]}}}, "dumps.app: type: must be one of"),
        ({"dumps": {"app": {"type": "mariadb", "image": "x"}}}, "image: unknown key"),
        ({"dumps": {"app": {"type": "mariadb", "test_image": ""}}}, "non-empty image"),
        ({"dumps": {"app": {"type": "sqlite", "test_image": "x"}}}, "not used"),
        ({"dumps": {"app": {"type": "sqlite", "prefix": "a/b"}}}, "prefix: must be"),
    ],
)
def test_invalid_sections(section, error):
    with pytest.raises(ub.ManifestError, match=re.escape(error)):
        ub.host_cfg({"defaults": {}, "hosts": {"host": section}}, "host")


def test_all_section_errors_are_reported_together():
    section = {"typo": 1, "max_age_days": -1, "required": "x"}
    with pytest.raises(ub.ManifestError) as e:
        ub.host_cfg({"defaults": section, "hosts": {}}, "host")
    assert all(word in str(e.value) for word in ("typo", "max_age_days", "required"))


def test_overrides_merge_objects_and_replace_arrays():
    manifest = {
        "defaults": {
            "required": ["a", "b"],
            "dumps": {"postgres": ["p"], "mariadb": ["m"]},
            "images": {"postgres": "postgres:17"},
        },
        "hosts": {"host": {"required": ["c"], "dumps": {"mariadb": []}}},
    }
    cfg = ub.host_cfg(manifest, "host")
    assert cfg["required"] == ["c"]
    assert cfg["dumps"] == {"postgres": ["p"], "mariadb": []}
    assert cfg["images"] == {"postgres": "postgres:17"}
    assert ub.host_cfg(manifest, "unlisted") == manifest["defaults"]


@pytest.mark.parametrize(
    "text, error",
    [
        (None, "manifest not found"),
        ("", "empty file"),
        ("{", "not valid JSON"),
        ("[]", "must contain a JSON object"),
        ('{"host-a": {}}', "host-a: unknown top-level key"),
        ('{"defaults": [1]}', "defaults: must be an object"),
        ('{"hosts": [1]}', "hosts: must be an object"),
        ('{"hosts": {"a": []}}', "hosts.a: must be an object"),
        ('{"defaults": {"typo": 1}}', "defaults.typo: unknown key"),
    ],
)
def test_unusable_manifest_files(tmp_path, text, error):
    path = tmp_path / "manifest.json"
    if text is not None:
        path.write_text(text)
    with pytest.raises(ub.ManifestError, match=re.escape(error)):
        ub.load_manifest(path)


def test_empty_manifest_directory_is_an_error(tmp_path):
    with pytest.raises(ub.ManifestError, match="no .json files"):
        ub.load_manifest(tmp_path)


def test_manifest_directory(tmp_path):
    (tmp_path / "defaults.json").write_text('{"required": ["a"]}')
    (tmp_path / "home.computer.json").write_text('{"required": ["b"]}')
    manifest = ub.load_manifest(tmp_path)
    assert ub.host_cfg(manifest, "home.computer") == {"required": ["b"]}
    assert ub.host_cfg(manifest, "other") == {"required": ["a"]}

    (tmp_path / "defaults.json").write_text('{"typo": 1}')
    with pytest.raises(ub.ManifestError, match="typo"):
        ub.load_manifest(tmp_path)
    (tmp_path / "defaults.json").write_text("[]")
    with pytest.raises(ub.ManifestError, match="JSON object"):
        ub.load_manifest(tmp_path)


@pytest.mark.parametrize(
    "raw, groups, ok",
    [("^x$", (), True), ("(", (), False), ("x", ("ts",), False)],
)
def test_env_patterns_are_checked_at_startup(raw, groups, ok):
    if ok:
        assert ub._compile_pattern(raw, "NAME", groups).match("x")
    else:
        with pytest.raises(SystemExit, match="NAME"):
            ub._compile_pattern(raw, "NAME", groups)


def test_discover_clients_skips_server_directories(tmp_path):
    root = ub.BACKUP_ROOT
    for name in ("host-b", "host-a", ".hidden", "urbackup", "clients"):
        (root / name).mkdir(parents=True)
    (root / "file").touch()
    (root / "link").symlink_to(root / "host-a")
    assert ub.discover_clients() == ["host-a", "host-b"]


def test_dump_names_are_grouped_by_database(tmp_path):
    names = [
        "app.2026-12-20T01:00:00+00:00.psql.gz",
        "app.2026-12-21T01:00:00+00:00.psql.gz",
        "app-db.2026-12-19T01:00:00+00:00.psql",
        "no-timestamp.sql",
    ]
    files = [tmp_path / n for n in names]
    for f in files:
        f.touch()
    latest = ub.latest_per_prefix(files, "g", "postgres")
    assert {f.name for f in latest} == set(names[1:])


def test_parse_default_dirs():
    value = "/etc/; /home/db-backups/ ;/opt/app|app;;C:\\data|data"
    expected = ["/etc/", "/home/db-backups/", "/opt/app", "C:\\data"]
    assert ub.parse_default_dirs(value) == expected
    assert ub.parse_default_dirs(None) == []


def test_derive_required(tmp_path):
    (tmp_path / "opt/app").mkdir(parents=True)
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/hosts").touch()
    (tmp_path / "db-backups").mkdir()
    (tmp_path / "notes.txt").touch()
    patterns, errors = ub.derive_required(
        tmp_path,
        [
            "/opt/app/",
            "/etc/hosts",
            "/home/db-backups/",  # stored without its parent
            "/root/notes.txt",
            "/srv/missing",
            "/opt/app",  # duplicate
            "/",
            "C:\\data",
            "/opt/../etc",
        ],
    )
    assert patterns == [
        "opt/app/**/*",
        "etc/hosts",
        "db-backups/**/*",
        "notes.txt",
        "srv/missing/**/*",
    ]
    assert len(errors) == 2


class FakeServer:
    """Stand-in for urbackup_api.urbackup_server."""

    def __init__(self, settings=None, usage=None, login=True):
        self.answers = {"settings": settings, "usage": usage, "login": login}
        self.calls = []

    def answer(self, name):
        self.calls.append(name)
        if isinstance(self.answers[name], Exception):
            raise self.answers[name]
        return self.answers[name]

    def login(self):
        return self.answer("login")

    def get_usage(self):
        return self.answer("usage")

    def get_client_settings(self, _client):
        return self.answer("settings")


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({"default_dirs": "/etc;/opt|opt"}, ["/etc", "/opt"]),
        ({"default_dirs": {"value": "/etc", "use": 1}}, ["/etc"]),
        ({"default_dirs": " "}, []),
        ({}, []),
        (None, []),
        (RuntimeError("no access"), []),
    ],
)
def test_default_dirs(settings, expected):
    assert ub.UrBackup(FakeServer(settings)).default_dirs("host") == expected


@pytest.mark.parametrize(
    "settings, expected",
    [
        ({"no_images": False}, True),
        ({"no_images": {"value": "0"}}, True),
        ({"no_images": True}, False),
        ({"no_images": "1"}, False),
        ({}, None),
        (RuntimeError("no access"), None),
    ],
)
def test_images_enabled(settings, expected):
    assert ub.UrBackup(FakeServer(settings)).images_enabled("host") is expected


def test_settings_are_read_once_per_client():
    server = FakeServer({"no_images": True, "default_dirs": "/etc"})
    api = ub.UrBackup(server)
    api.images_enabled("a"), api.default_dirs("a"), api.default_dirs("b")
    assert server.calls == ["settings", "settings"]


def test_usage_by_client_name():
    entry = {"name": "host", "used": 1}
    assert ub.UrBackup(FakeServer(usage=[entry])).usage() == {"host": entry}
    assert ub.UrBackup(FakeServer(usage=None)).usage() == {}
    assert ub.UrBackup(FakeServer(usage=RuntimeError("no"))).usage() == {}


@pytest.mark.parametrize("login", [True, False, OSError("refused")])
def test_connect(monkeypatch, login):
    monkeypatch.setattr(ub, "urbackup_server", lambda *_: FakeServer(login=login))
    assert isinstance(ub.UrBackup.connect(), ub.UrBackup) is (login is True)


@pytest.fixture
def requests(monkeypatch):
    sent = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self):
            return b""

    monkeypatch.setattr(
        ub.urllib.request, "urlopen", lambda req, **_: sent.append(req) or Response()
    )
    return sent


def test_ntfy_request(monkeypatch, requests):
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example/")
    monkeypatch.setenv("NTFY_TOPIC", "backups")
    monkeypatch.setenv("NTFY_TOKEN", "tk_secret")
    ub.ntfy("Title", "café", "high")
    (req,) = requests
    assert req.full_url == "https://ntfy.example/backups"
    assert req.data == "café".encode()
    assert req.get_header("Title") == "Title"
    assert req.get_header("Priority") == "high"
    assert req.get_header("Tags") == "rotating_light"
    assert req.get_header("Authorization") == "Bearer tk_secret"


def test_ntfy_title_with_any_client_name(monkeypatch, requests):
    monkeypatch.setenv("NTFY_TOPIC", "backups")
    ub.ntfy("Client stale: 事務所", "body")
    title = requests[0].get_header("Title")
    assert title.isascii()
    assert str(make_header(decode_header(title))) == "Client stale: 事務所"


def test_ntfy_without_topic_or_token(monkeypatch, requests):
    monkeypatch.delenv("NTFY_TOKEN", raising=False)
    ub.ntfy("Title", "body")
    assert requests == []
    monkeypatch.setenv("NTFY_TOPIC", "backups")
    ub.ntfy("Title", "body")
    assert not requests[0].has_header("Authorization")


def test_ntfy_failure_is_logged_not_raised(monkeypatch, capsys):
    def refuse(*_args, **_kwargs):
        raise OSError("refused")

    monkeypatch.setenv("NTFY_TOPIC", "backups")
    monkeypatch.setattr(ub.urllib.request, "urlopen", refuse)
    ub.ntfy("Title", "body")
    assert "ntfy publish failed: refused" in capsys.readouterr().out


def test_documented_manifests_are_valid(tmp_path):
    pages = ("Quick-Start", "Manifest")
    docs = (REPO / "README.md").read_text() + "".join(map(wiki_page, pages))
    blocks = re.findall(r"```json\n\s*(\{.*?)```", docs, re.DOTALL)
    assert blocks
    for block in blocks:
        path = tmp_path / "manifest.json"
        path.write_text(block)
        manifest = ub.load_manifest(path)
        for client in ("unlisted", *manifest["hosts"]):
            ub.host_cfg(manifest, client)


def test_sample_layouts_are_equivalent():
    assert ub.load_manifest(REPO / "hosts") == ub.load_manifest(
        REPO / "manifest.json.example"
    )


def test_every_manifest_key_is_documented_and_in_the_sample():
    docs = wiki_page("Manifest")
    sample = (REPO / "manifest.json.example").read_text()
    for key in ub.SECTION_KEYS:
        assert f"| `{key}" in docs
        assert f'"{key}"' in sample


def test_every_environment_variable_is_documented():
    docs = wiki_page("Configuration")
    for source in ("ubcommon.py", "ubnotify.py", "ubverify.py"):
        for name in re.findall(
            r'environ\.get\(\s*"(\w+)"', (REPO / source).read_text()
        ):
            assert f"`{name}`" in docs, name
