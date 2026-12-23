import json
import shutil
import subprocess
import sys
from pathlib import Path

from sync_core import build_manifest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "scripts" / "reconcile_repo_data.py"


def run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def prepare_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "data").mkdir()
    shutil.copy2(SCRIPT, repo / "scripts" / "reconcile_repo_data.py")
    shutil.copy2(PROJECT_ROOT / "sync_core.py", repo / "sync_core.py")
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.name", "PySmartHome test")
    run_git(repo, "config", "user.email", "pysmarthome-test@example.invalid")
    return repo


def commit_data(repo: Path, message: str) -> None:
    run_git(repo, "add", "data/")
    run_git(repo, "commit", "-m", message, "-q")


def run_reconciler(repo: Path) -> None:
    subprocess.run(
        [sys.executable, "scripts/reconcile_repo_data.py"],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_daily_reconciler_restores_deleted_file_from_git_history(tmp_path):
    repo = prepare_repo(tmp_path)
    name = "esp32_1_2026-12-18.csv"
    original = b"time,temperature,humidity\n10:00:00,22.50,40.00\n10:01:00,22.60,41.00\n"
    (repo / "data" / name).write_bytes(original)
    manifest = build_manifest({name: original})
    (repo / "data" / "sync_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    commit_data(repo, "baseline")

    (repo / "data" / name).unlink()
    commit_data(repo, "simulate deleted sensor history")

    run_reconciler(repo)
    assert (repo / "data" / name).read_bytes() == original
    repaired_manifest = json.loads((repo / "data" / "sync_manifest.json").read_text(encoding="utf-8"))
    assert repaired_manifest["files"][name]["sha256"] == manifest["files"][name]["sha256"]


def test_daily_reconciler_restores_valid_but_truncated_csv(tmp_path):
    repo = prepare_repo(tmp_path)
    name = "esp32_s3_2026-12-18.csv"
    original = b"time,temperature,humidity\n10:00:00,22.50,40.00\n10:01:00,22.60,41.00\n10:02:00,22.70,42.00\n"
    (repo / "data" / name).write_bytes(original)
    manifest = build_manifest({name: original})
    (repo / "data" / "sync_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    commit_data(repo, "baseline")

    truncated = b"time,temperature,humidity\n10:00:00,22.50,40.00\n"
    (repo / "data" / name).write_bytes(truncated)
    commit_data(repo, "simulate silent truncation")

    run_reconciler(repo)
    assert (repo / "data" / name).read_bytes() == original


def test_daily_reconciler_recovers_history_when_manifest_and_file_are_missing(tmp_path):
    repo = prepare_repo(tmp_path)
    name = "esp32_1_2026-12-17.csv"
    original = b"time,temperature,humidity\n09:00:00,21.10,38.00\n09:01:00,21.20,39.00\n"
    (repo / "data" / name).write_bytes(original)
    manifest = build_manifest({name: original})
    (repo / "data" / "sync_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    commit_data(repo, "baseline with manifest")

    (repo / "data" / name).unlink()
    (repo / "data" / "sync_manifest.json").unlink()
    commit_data(repo, "simulate loss of file and manifest")

    run_reconciler(repo)
    assert (repo / "data" / name).read_bytes() == original
    regenerated = json.loads((repo / "data" / "sync_manifest.json").read_text(encoding="utf-8"))
    assert name in regenerated["files"]
