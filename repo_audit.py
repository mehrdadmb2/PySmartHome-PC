"""Read-only source-tree audit between the local checkout and a GitHub branch.

Runtime data and secrets are intentionally excluded. The audit never writes,
deletes, or repairs project source files: it only reports drift for review.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from sync_core import git_blob_sha

EXCLUDED_DIRS = {
    ".git", "data", "__pycache__", ".pytest_cache", ".venv", "venv",
    "build", "dist", "node_modules", ".idea", ".vscode", "coverage",
    # Optional vendor/project overlays are not part of the deployed app tree.
    "EXTERNAL_PATCHES",
}
EXCLUDED_FILES = {"config.txt", ".DS_Store", "Thumbs.db"}
MAX_SOURCE_FILE_BYTES = 64 * 1024 * 1024
UTC = dt.timezone.utc


def _excluded(relative: Path) -> bool:
    parts = relative.parts
    if not parts:
        return True
    if any(part in EXCLUDED_DIRS for part in parts):
        return True
    name = relative.name
    # Market JSON documents are generated runtime snapshots and can differ
    # between local cache and repository without representing source drift.
    if len(parts) >= 2 and parts[0].lower() == "market" and name.lower().endswith(".json"):
        return True
    if name in EXCLUDED_FILES:
        return True
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    if name.endswith((".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp")):
        return True
    return False


def inventory_local_source(root: Path) -> tuple[dict[str, str], list[str]]:
    """Return relative-path -> Git blob SHA for source files, without runtime data."""
    root = Path(root).resolve()
    hashes: dict[str, str] = {}
    warnings: list[str] = []
    for path in root.rglob("*"):
        try:
            relative = path.relative_to(root)
            if _excluded(relative) or path.is_symlink() or not path.is_file():
                continue
            size = path.stat().st_size
            if size > MAX_SOURCE_FILE_BYTES:
                warnings.append(f"{relative.as_posix()}: skipped, exceeds {MAX_SOURCE_FILE_BYTES} bytes")
                continue
            raw = path.read_bytes()
            hashes[relative.as_posix()] = git_blob_sha(raw)
        except OSError as exc:
            warnings.append(f"{path.relative_to(root).as_posix()}: read failed ({type(exc).__name__})")
    return hashes, warnings


def audit_repository_files(
    root: Path,
    owner: str,
    repo: str,
    branch: str,
    *,
    token: str = "",
    session: requests.Session | None = None,
    timeout: int = 12,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compare all eligible local source files with a recursive GitHub tree.

    ``now_utc`` is required so audit records cannot be dated by the host clock.
    GitHub's tree API returns Git blob SHA values, allowing a one-request
    content comparison without downloading every remote file.
    """
    if now_utc is None:
        raise ValueError("trusted server time is required for a repository audit")
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)
    now_utc = now_utc.astimezone(UTC)

    client = session or requests.Session()
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{quote(branch, safe='')}?recursive=1"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "PySmartHome-PC/5.2.0-repo-audit",
        "Cache-Control": "no-cache",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    response = client.get(url, headers=headers, timeout=(3, max(5, int(timeout))))
    response.raise_for_status()
    document = response.json()
    if not isinstance(document, dict) or not isinstance(document.get("tree"), list):
        raise ValueError("GitHub returned an invalid repository tree")
    if document.get("truncated"):
        raise ValueError("GitHub tree was truncated; refusing to report an incomplete audit")

    remote: dict[str, str] = {}
    for entry in document["tree"]:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        path = str(entry.get("path") or "")
        if not path:
            continue
        relative = Path(path)
        if _excluded(relative):
            continue
        sha = entry.get("sha")
        if isinstance(sha, str) and len(sha) == 40:
            remote[path] = sha

    local, warnings = inventory_local_source(Path(root))
    missing_local = sorted(set(remote) - set(local))
    local_only = sorted(set(local) - set(remote))
    mismatched = sorted(path for path in set(local) & set(remote) if local[path] != remote[path])
    ok = not (missing_local or local_only or mismatched or warnings)
    return {
        "ok": ok,
        "checked_at": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "repository": f"{owner}/{repo}",
        "branch": branch,
        "remote_files": len(remote),
        "local_files": len(local),
        "matching_files": len(set(remote) & set(local)) - len(mismatched),
        "missing_local_count": len(missing_local),
        "local_only_count": len(local_only),
        "mismatched_count": len(mismatched),
        "warning_count": len(warnings),
        "missing_local": missing_local[:200],
        "local_only": local_only[:200],
        "mismatched": mismatched[:200],
        "warnings": warnings[:100],
        "excluded": ["data/", ".env* except .env.example", "config.txt", "cache/build folders", "logs/temp files"],
        "read_only": True,
    }
