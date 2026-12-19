#!/usr/bin/env python3
"""Weekly repository-side validation and recovery of sensor history.

This Action can reach GitHub, not a PC hidden behind a home router. It repairs
the repository from its own last verified Git blobs. The local server performs
the complementary operation: download repo-only/recoverable files and publish
all local-only or appended records during its weekly full-history reconciliation when the PC is online.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
MANIFEST_PATH = DATA_DIR / "sync_manifest.json"
MANAGED_JSON = {"status.json", "outage_schedule.json"}

sys.path.insert(0, str(ROOT))
from sync_core import (  # noqa: E402
    build_manifest,
    canonicalize_sensor_csv,
    is_sensor_csv_name,
    merge_json_data,
    merge_sensor_csv,
    validate_managed_file,
)


def git(*args: str, check: bool = True) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False,
    )
    if check and result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace").strip() or f"git {' '.join(args)} failed")
    return result.stdout


def managed_names() -> set[str]:
    names = set()
    if not DATA_DIR.exists():
        return names
    for path in DATA_DIR.iterdir():
        if path.is_file() and (is_sensor_csv_name(path.name) or path.name in MANAGED_JSON):
            names.add(path.name)
    return names


def historical_managed_names() -> set[str]:
    """Find every managed file ever committed, even if its manifest was lost."""
    paths = git("log", "--all", "--format=", "--name-only", "--", "data", check=False)
    names: set[str] = set()
    for value in paths.decode("utf-8", "replace").splitlines():
        value = value.strip()
        if not value.startswith("data/") or "/" in value[5:]:
            continue
        name = value[5:]
        if is_sensor_csv_name(name) or name in MANAGED_JSON:
            names.add(name)
    return names


def load_manifest() -> dict[str, Any]:
    try:
        payload = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        if payload.get("schema_version") == 1 and isinstance(payload.get("files"), dict):
            return payload
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        pass
    return {}


def historical_versions(name: str) -> list[bytes]:
    path = f"data/{name}"
    commits = git("log", "--all", "--format=%H", "--", path, check=False).decode("ascii", "ignore").splitlines()
    found: list[bytes] = []
    seen: set[str] = set()
    for commit in commits:
        raw = git("show", f"{commit}:{path}", check=False)
        if not raw:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        try:
            validate_managed_file(name, raw)
        except ValueError:
            continue
        found.append(raw)
    return found


def expected_backup(name: str, expected: dict[str, Any] | None) -> bytes | None:
    """Fetch the manifest's exact immutable Git object without scanning history."""
    sha = expected.get("git_blob_sha") if isinstance(expected, dict) else None
    if not isinstance(sha, str) or len(sha) != 40:
        return None
    raw = git("cat-file", "blob", sha, check=False)
    if not raw:
        return None
    try:
        validate_managed_file(name, raw)
        return raw
    except ValueError:
        return None


def recover_file(name: str, current: bytes | None, expected: dict[str, Any] | None) -> bytes | None:
    expected_hash = expected.get("sha256") if isinstance(expected, dict) else None
    expected_rows = expected.get("rows") if isinstance(expected, dict) else None

    # Fast path for the normal scheduled run: hash match against the last
    # verified manifest means the file is unchanged, so do not parse millions
    # of rows on every weekly Action invocation.
    if current is not None and expected_hash and b"\x00" not in current:
        if hashlib.sha256(current).hexdigest() == expected_hash:
            return current

    current_info = None
    if current is not None:
        try:
            current_info = validate_managed_file(name, current)
        except ValueError:
            current_info = None
        if current_info is not None:
            original = current
            if name.endswith(".csv") and b"\x00" in current:
                current = canonicalize_sensor_csv(current)
                current_info = validate_managed_file(name, current)
            if current == original and expected_hash and hashlib.sha256(current).hexdigest() == expected_hash:
                # The overwhelmingly common daily case: exact manifest match.
                # Do not scan years of Git history for a file already proven healthy.
                return current

    backup = expected_backup(name, expected)
    current_invalid = current is not None and current_info is None
    current_short = (
        current_info is not None
        and isinstance(expected_rows, int)
        and current_info.get("rows", 0) < expected_rows
    )
    if current is None or current_invalid or current_short:
        if backup is not None:
            return backup

    if name.endswith(".csv"):
        # Only walk history when the manifest is unavailable or its exact object
        # has disappeared. Prefer the largest valid append-only revision.
        baseline = backup
        if baseline is None:
            versions = historical_versions(name)
            baseline = max(
                versions,
                key=lambda raw: validate_managed_file(name, raw).get("rows", 0),
                default=None,
            )
            if baseline is not None:
                baseline = canonicalize_sensor_csv(baseline)
        if current_info is None:
            return baseline
        if baseline is None or current == baseline:
            return current
        merged, _ = merge_sensor_csv(current, baseline)
        return merged

    if current_info is None:
        if backup is not None:
            return backup
        versions = historical_versions(name)
        return versions[0] if versions else None

    if backup is not None:
        return merge_json_data(name, current, backup)

    # Manifest recovery path: a deleted manifest cannot hide a historically
    # committed outage/status file. Merge versions oldest-to-newest.
    versions = historical_versions(name)
    merged = current
    for historical in reversed(versions):
        merged = merge_json_data(name, merged, historical)
    return merged


def write_atomic(path: Path, raw: bytes) -> None:
    temporary = path.with_name(f".{path.name}.recovery.tmp")
    with temporary.open("wb") as handle:
        handle.write(raw)
        handle.flush()
    temporary.replace(path)


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest()
    expected_files = manifest.get("files", {}) if isinstance(manifest.get("files"), dict) else {}
    names = managed_names() | set(expected_files) | historical_managed_names()
    recovered: list[str] = []
    skipped: list[str] = []

    for name in sorted(names):
        if not (is_sensor_csv_name(name) or name in MANAGED_JSON):
            continue
        path = DATA_DIR / name
        current = path.read_bytes() if path.is_file() else None
        expected = expected_files.get(name) if isinstance(expected_files, dict) else None
        repaired = recover_file(name, current, expected)
        if repaired is None:
            skipped.append(name)
            print(f"WARN {name}: no valid local or historical version was found")
            continue
        if current != repaired:
            write_atomic(path, repaired)
            recovered.append(name)
            print(f"REPAIRED {name}: {len(repaired)} bytes")
        else:
            print(f"OK {name}: {len(repaired)} bytes")

    all_files: dict[str, bytes] = {}
    for name in managed_names():
        raw = (DATA_DIR / name).read_bytes()
        try:
            validate_managed_file(name, raw)
        except ValueError as exc:
            print(f"ERROR {name}: invalid after recovery: {exc}")
            return 2
        all_files[name] = raw

    new_manifest = build_manifest(all_files, cached_manifest=manifest)
    if manifest.get("files") == new_manifest.get("files") and manifest.get("generated_at"):
        new_manifest["generated_at"] = manifest["generated_at"]
    manifest_raw = (json.dumps(new_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    old_raw = MANIFEST_PATH.read_bytes() if MANIFEST_PATH.is_file() else None
    if old_raw != manifest_raw:
        write_atomic(MANIFEST_PATH, manifest_raw)
        print(f"UPDATED data/sync_manifest.json for {len(all_files)} valid file(s)")

    print(f"SUMMARY valid={len(all_files)} recovered={len(recovered)} unresolved={len(skipped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
