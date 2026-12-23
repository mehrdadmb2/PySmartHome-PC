from __future__ import annotations

import datetime as dt
from pathlib import Path

from repo_audit import audit_repository_files, inventory_local_source
from sync_core import git_blob_sha


class FakeResponse:
    def __init__(self, tree):
        self._tree = tree

    def raise_for_status(self):
        return None

    def json(self):
        return {"tree": self._tree, "truncated": False}


class FakeSession:
    def __init__(self, tree):
        self.tree = tree
        self.url = None

    def get(self, url, **kwargs):
        self.url = url
        return FakeResponse(self.tree)


def test_local_inventory_excludes_secrets_runtime_data_and_cache(tmp_path: Path):
    (tmp_path / "app.js").write_text("app", encoding="utf-8")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "room.csv").write_text("sensitive", encoding="utf-8")
    (tmp_path / "config.txt").write_text("token secret", encoding="utf-8")
    (tmp_path / ".env").write_text("secret", encoding="utf-8")
    (tmp_path / ".env.example").write_text("example", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "app.pyc").write_bytes(b"bytecode")
    inventory, warnings = inventory_local_source(tmp_path)
    assert set(inventory) == {"app.js", ".env.example"}
    assert warnings == []


def test_repository_audit_reports_mismatch_and_untracked_without_writing(tmp_path: Path):
    (tmp_path / "app.js").write_text("local version", encoding="utf-8")
    (tmp_path / "notes.md").write_text("local-only", encoding="utf-8")
    remote_tree = [
        {"path": "app.js", "type": "blob", "sha": git_blob_sha(b"remote version")},
        {"path": "README.md", "type": "blob", "sha": git_blob_sha(b"readme")},
        {"path": "data/room.csv", "type": "blob", "sha": git_blob_sha(b"excluded")},
    ]
    session = FakeSession(remote_tree)
    now = dt.datetime(2026, 12, 23, 8, 30, tzinfo=dt.timezone.utc)
    result = audit_repository_files(tmp_path, "owner", "repo", "main", session=session, now_utc=now)
    assert result["mismatched"] == ["app.js"]
    assert result["missing_local"] == ["README.md"]
    assert result["local_only"] == ["notes.md"]
    assert result["read_only"] is True
    assert (tmp_path / "app.js").read_text(encoding="utf-8") == "local version"


def test_repository_audit_refuses_trusted_time_missing(tmp_path: Path):
    try:
        audit_repository_files(tmp_path, "owner", "repo", "main", session=FakeSession([]))
    except ValueError as exc:
        assert "trusted server time" in str(exc)
    else:
        raise AssertionError("audit must not create local-clock audit records")



def test_source_audit_ignores_external_overlays_and_generated_market_snapshots(tmp_path: Path):
    (tmp_path / "app.js").write_text("app", encoding="utf-8")
    (tmp_path / "market" / "currencies").mkdir(parents=True)
    (tmp_path / "market" / "currencies" / "usd.json").write_text("{}", encoding="utf-8")
    (tmp_path / "market" / "README.md").write_text("instructions", encoding="utf-8")
    (tmp_path / "EXTERNAL_PATCHES" / "vendor").mkdir(parents=True)
    (tmp_path / "EXTERNAL_PATCHES" / "vendor" / "patch.yml").write_text("workflow", encoding="utf-8")
    inventory, warnings = inventory_local_source(tmp_path)
    assert set(inventory) == {"app.js", "market/README.md"}
    assert warnings == []
