"""Shared, deterministic validation and merge primitives for data reconciliation.

The local Flask service and the scheduled GitHub Action both use these rules so
that a file accepted by one side is interpreted identically by the other.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import math
import re
from typing import Any

SENSOR_NAME_RE = re.compile(r"^(esp32_1|esp32_s3)_([0-9]{4}-[0-9]{2}-[0-9]{2})\.csv$")
MAX_CSV_BYTES = 5 * 1024 * 1024
MAX_CSV_ROWS = 150_000


def is_sensor_csv_name(name: str) -> bool:
    match = SENSOR_NAME_RE.fullmatch(name or "")
    if not match:
        return False
    try:
        dt.date.fromisoformat(match.group(2))
        return True
    except ValueError:
        return False


def git_blob_sha(raw: bytes) -> str:
    """Return the SHA-1 Git uses for a blob (matches the Git Trees API)."""
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def parse_sensor_csv(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        raise ValueError("CSV is empty")
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("CSV exceeds the 5 MiB limit")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV must be UTF-8 encoded") from exc

    try:
        # csv.reader avoids allocating a DictReader dictionary for every one of
        # the potentially millions of historical measurements in the archive.
        reader = csv.reader(io.StringIO(text, newline=""))
        first_row = next(reader, None)
        headers = [str(value or "").replace("\x00", "").strip().lower() for value in (first_row or [])]
        if not {"time", "temperature", "humidity"}.issubset(set(headers)):
            raise ValueError("CSV must contain time, temperature and humidity columns")
        time_index = headers.index("time")
        temperature_index = headers.index("temperature")
        humidity_index = headers.index("humidity")

        rows: list[dict[str, Any]] = []
        for line_number, row in enumerate(reader, start=2):
            if not row or not any(value not in (None, "") for value in row):
                continue
            try:
                time_value = str(row[time_index] if time_index < len(row) else "").replace("\x00", "").strip()
                temperature_value = str(row[temperature_index] if temperature_index < len(row) else "").replace("\x00", "").strip()
                humidity_value = str(row[humidity_index] if humidity_index < len(row) else "").replace("\x00", "").strip()
                dt.datetime.strptime(time_value, "%H:%M:%S")
                temperature = float(temperature_value)
                humidity = float(humidity_value)
            except (TypeError, ValueError, IndexError) as exc:
                raise ValueError(f"invalid measurement at CSV line {line_number}") from exc
            if not math.isfinite(temperature) or not -40 <= temperature <= 100:
                raise ValueError(f"invalid temperature at CSV line {line_number}")
            if not math.isfinite(humidity) or not 0 <= humidity <= 100:
                raise ValueError(f"invalid humidity at CSV line {line_number}")
            rows.append({
                "time": time_value,
                "temperature": round(temperature, 2),
                "humidity": round(humidity, 2),
            })
            if len(rows) > MAX_CSV_ROWS:
                raise ValueError(f"CSV exceeds {MAX_CSV_ROWS:,} rows")
    except csv.Error as exc:
        raise ValueError(f"CSV parsing failed: {exc}") from exc

    if not rows:
        raise ValueError("CSV has no valid sensor measurements")
    return rows


def serialize_sensor_rows(rows: list[dict[str, Any]]) -> bytes:
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        time_value = str(row["time"])
        temperature = float(row["temperature"])
        humidity = float(row["humidity"])
        key = (time_value, f"{temperature:.2f}", f"{humidity:.2f}")
        unique[key] = {
            "time": time_value,
            "temperature": temperature,
            "humidity": humidity,
        }
    ordered = sorted(unique.values(), key=lambda item: (
        item["time"], item["temperature"], item["humidity"]
    ))
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["time", "temperature", "humidity"])
    for item in ordered:
        writer.writerow([
            item["time"],
            f"{item['temperature']:.2f}",
            f"{item['humidity']:.2f}",
        ])
    return output.getvalue().encode("utf-8")


def canonicalize_sensor_csv(raw: bytes) -> bytes:
    """Normalize line endings, remove harmless NUL bytes, and deduplicate rows."""
    return serialize_sensor_rows(parse_sensor_csv(raw))


def merge_sensor_csv(local_raw: bytes, remote_raw: bytes) -> tuple[bytes, int]:
    local_rows = parse_sensor_csv(local_raw)
    remote_rows = parse_sensor_csv(remote_raw)
    merged = serialize_sensor_rows(local_rows + remote_rows)
    merged_count = len(parse_sensor_csv(merged))
    return merged, merged_count


def _valid_iso_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 64:
        return False
    try:
        dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def validate_json_data(name: str, raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{name} is not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict) or not payload:
        raise ValueError(f"{name} must contain a non-empty JSON object")

    if name == "status.json":
        if "generated_at" in payload:
            if not _valid_iso_timestamp(payload.get("generated_at")):
                raise ValueError("status.json has an invalid generated_at timestamp")
            # A future-dated snapshot used to win lexicographic timestamp merges,
            # keeping stale GitHub Pages data in place indefinitely. Treat a
            # timestamp more than one minute ahead as clock-skew/corruption.
            stamp = dt.datetime.fromisoformat(str(payload["generated_at"]).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
            if stamp.astimezone(dt.timezone.utc) > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1):
                raise ValueError("status.json generated_at is in the future; refusing to trust stale/clock-skewed snapshot")
        if "nodes" in payload and not isinstance(payload.get("nodes"), dict):
            raise ValueError("status.json nodes must be an object")
        if "server" in payload:
            if not isinstance(payload.get("server"), dict):
                raise ValueError("status.json server must be an object")
            for marker_name in (
                "publish_attempt_at", "last_successful_sync_at", "last_sync_attempt_at", "last_publish",
            ):
                publish_marker = payload["server"].get(marker_name)
                if publish_marker is None:
                    continue
                if not _valid_iso_timestamp(publish_marker):
                    raise ValueError(f"status.json has an invalid {marker_name} timestamp")
                marker = dt.datetime.fromisoformat(str(publish_marker).replace("Z", "+00:00"))
                if marker.tzinfo is None:
                    marker = marker.replace(tzinfo=dt.timezone.utc)
                if marker.astimezone(dt.timezone.utc) > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1):
                    raise ValueError(f"status.json {marker_name} is in the future; refusing to trust clock-skewed snapshot")
        return payload

    if name == "outage_schedule.json":
        clean: dict[str, dict[str, str]] = {}
        for date_value, item in payload.items():
            try:
                dt.date.fromisoformat(str(date_value))
            except ValueError as exc:
                raise ValueError(f"outage_schedule.json has an invalid date: {date_value}") from exc
            if not isinstance(item, dict):
                raise ValueError(f"outage entry {date_value} must be an object")
            start, end = item.get("start"), item.get("end")
            if not (isinstance(start, str) and isinstance(end, str)):
                raise ValueError(f"outage entry {date_value} has invalid times")
            try:
                start_minutes = int(start[:2]) * 60 + int(start[3:5]) if re.fullmatch(r"\d{2}:\d{2}", start) else -1
                end_minutes = int(end[:2]) * 60 + int(end[3:5]) if re.fullmatch(r"\d{2}:\d{2}", end) else -1
            except (TypeError, ValueError):
                start_minutes = end_minutes = -1
            if not (540 <= start_minutes <= 1140 and 660 <= end_minutes <= 1260 and end_minutes - start_minutes == 120):
                raise ValueError(f"outage entry {date_value} must be a valid 2-hour slot between 09:00 and 21:00")
            clean[str(date_value)] = {"start": start, "end": end}
        if not clean:
            raise ValueError("outage_schedule.json contains no valid dates")
        return clean

    raise ValueError(f"unsupported managed JSON file: {name}")


def merge_json_data(name: str, local_raw: bytes, remote_raw: bytes) -> bytes:
    local = validate_json_data(name, local_raw)
    remote = validate_json_data(name, remote_raw)
    if name == "status.json":
        local_stamp = local.get("generated_at", "")
        remote_stamp = remote.get("generated_at", "")
        winner = local if str(local_stamp) >= str(remote_stamp) else remote
        return (json.dumps(winner, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    # Outage schedules are maps keyed by date. Keep the union; local values win
    # for same-day conflicts because local edits are the live control-plane input.
    merged = dict(remote)
    merged.update(local)
    return (json.dumps(dict(sorted(merged.items())), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def validate_managed_file(name: str, raw: bytes) -> dict[str, Any]:
    if is_sensor_csv_name(name):
        rows = parse_sensor_csv(raw)
        return {"rows": len(rows)}
    if name in {"status.json", "outage_schedule.json"}:
        payload = validate_json_data(name, raw)
        return {"rows": len(payload)}
    raise ValueError(f"unsupported managed file: {name}")


def build_manifest(
    files: dict[str, bytes],
    cached_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a manifest, reusing row counts only for exact validated hashes.

    Hashing every file is inexpensive compared with parsing millions of CSV
    rows. A cached row count is trusted only when both the SHA-256 and byte
    length match the previous manifest and the file has no known NUL damage.
    Any changed or uncertain file is fully validated again.
    """
    cached_files = cached_manifest.get("files", {}) if isinstance(cached_manifest, dict) else {}
    if not isinstance(cached_files, dict):
        cached_files = {}

    entries: dict[str, dict[str, Any]] = {}
    for name in sorted(files):
        raw = files[name]
        sha256 = hashlib.sha256(raw).hexdigest()
        cached = cached_files.get(name)
        cached_rows = cached.get("rows") if isinstance(cached, dict) else None
        cache_is_valid = (
            isinstance(cached, dict)
            and cached.get("sha256") == sha256
            and cached.get("size_bytes", len(raw)) == len(raw)
            and isinstance(cached_rows, int)
            and cached_rows >= 0
            and b"\x00" not in raw
        )
        details = {"rows": cached_rows} if cache_is_valid else validate_managed_file(name, raw)
        entries[name] = {
            "sha256": sha256,
            "git_blob_sha": git_blob_sha(raw),
            "size_bytes": len(raw),
            **details,
        }
    return {
        "schema_version": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "file_count": len(entries),
        "files": entries,
    }
