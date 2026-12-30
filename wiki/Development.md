# Development

The code needs Python 3.14 or newer.

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check . && mypy ubcommon.py ubnotify.py ubverify.py
shellcheck urbackup_prefilebackup
pytest                   # includes real restore drills in throwaway containers
pytest -m "not docker"   # quick run without docker
```

The tests also check that `hosts/` and `manifest.json.example` describe the same
manifest, that the examples in [Manifest](Manifest) are valid, and that every manifest
key and
environment variable is documented.

## Editing the wiki

These pages live in `wiki/` in the main repository. Edit them there, in the same commit
or pull request as the code they describe. CI publishes the folder to the GitHub wiki on
every push to `main`, so changes made in the wiki web editor are overwritten.
