#!/usr/bin/env python3
"""Verify a PySmartHome-PC recovery bundle without modifying any files."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DATA = ROOT / "data"
SENSOR_RE = re.compile(r"^(esp32_1|esp32_s3)_(\d{4}-\d{2}-\d{2})\.csv$")


def main() -> int:
    manifest_path = DATA / "sync_manifest.json"
    status_path = DATA / "status.json"
    if not manifest_path.is_file() or not status_path.is_file():
        print("FAIL: data/status.json or data/sync_manifest.json is missing")
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    status = json.loads(status_path.read_text(encoding="utf-8"))
    active_day = str(status.get("server", {}).get("active_day") or "")
    try:
        now = dt.datetime.fromisoformat(str(status["generated_at"]).replace("Z", "+00:00"))
        if now.tzinfo is None:
            now = now.replace(tzinfo=dt.timezone.utc)
        now = now.astimezone(dt.timezone.utc)
    except (KeyError, TypeError, ValueError):
        print("FAIL: status.generated_at is invalid")
        return 2

    failures: list[str] = []
    csv_count = 0
    for name, metadata in (manifest.get("files") or {}).items():
        path = DATA / name
        if not path.is_file():
            failures.append(f"missing: {name}")
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != metadata.get("sha256"):
            failures.append(f"SHA-256 mismatch: {name}")
            continue
        if len(raw) != metadata.get("size_bytes"):
            failures.append(f"size mismatch: {name}")
            continue
        match = SENSOR_RE.fullmatch(name)
        if match:
            csv_count += 1
            try:
                from sync_core import validate_managed_file
                details = validate_managed_file(name, raw, now_utc=now)
                if details.get("rows") != metadata.get("rows"):
                    failures.append(f"row-count mismatch: {name}")
            except Exception as exc:
                failures.append(f"CSV invalid: {name}: {exc}")
    future_active = []
    for path in DATA.glob("esp32_*.csv"):
        match = SENSOR_RE.fullmatch(path.name)
        if match and active_day and match.group(2) > active_day:
            future_active.append(path.name)
    if future_active:
        failures.append("future-dated active files: " + ", ".join(sorted(future_active)))

    expected_files = int(manifest.get("file_count", -1))
    print(f"Manifest entries: {expected_files}")
    print(f"Verified sensor CSV files: {csv_count}")
    print(f"Active day: {active_day}")
    print(f"Quarantine exists: {(DATA / '_quarantine').is_dir()}")
    if failures:
        print("FAILURES:")
        for item in failures:
            print(" - " + item)
        return 1
    print("PASS: all manifest files match their SHA-256, byte size and row count; no future-dated CSV remains active.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
