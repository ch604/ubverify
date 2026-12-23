import pytest

import ubcommon
import ubverify


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Point every path at tmp_path and make sure nothing is sent to ntfy."""
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    for name in ("BACKUP_ROOT", "DRILL_DIR", "REPORT_DIR"):
        for module in (ubcommon, ubverify):
            monkeypatch.setattr(module, name, tmp_path / name.lower(), raising=False)


@pytest.fixture
def backup(tmp_path):
    """An empty backup directory for client 'host'."""
    path = tmp_path / "backup_root" / "host" / "261222-0100"
    (path / "dumps").mkdir(parents=True)
    return path
