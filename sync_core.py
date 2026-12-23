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


def summarize_timestamp_conflicts(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Count same-second readings with different values without changing data.

    A timestamp collision is ambiguous: the code cannot infer which sensor
    reading is authoritative, so callers must report it and preserve both.
    """
    grouped: dict[str, list[tuple[float, float]]] = {}
    for row in rows:
        try:
            stamp = str(row["time"])
            value = (round(float(row["temperature"]), 2), round(float(row["humidity"]), 2))
        except (KeyError, TypeError, ValueError):
            continue
        grouped.setdefault(stamp, []).append(value)

    conflicts = [values for values in grouped.values() if len(set(values)) > 1]
    return {
        "conflicting_timestamps": len(conflicts),
        "conflicting_rows": sum(len(values) for values in conflicts),
    }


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


def validate_json_data(name: str, raw: bytes, now_utc: dt.datetime | None = None) -> dict[str, Any]:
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
            reference_now = now_utc or dt.datetime.now(dt.timezone.utc)
            if reference_now.tzinfo is None:
                reference_now = reference_now.replace(tzinfo=dt.timezone.utc)
            if stamp.astimezone(dt.timezone.utc) > reference_now.astimezone(dt.timezone.utc) + dt.timedelta(minutes=1):
                raise ValueError("status.json generated_at is in the future; refusing to trust stale/clock-skewed snapshot")
        if "nodes" in payload and not isinstance(payload.get("nodes"), dict):
            raise ValueError("status.json nodes must be an object")
        if "server" in payload:
            if not isinstance(payload.get("server"), dict):
                raise ValueError("status.json server must be an object")
            publish_marker = payload["server"].get("publish_attempt_at")
            if publish_marker is not None:
                if not _valid_iso_timestamp(publish_marker):
                    raise ValueError("status.json has an invalid publish_attempt_at timestamp")
                marker = dt.datetime.fromisoformat(str(publish_marker).replace("Z", "+00:00"))
                if marker.tzinfo is None:
                    marker = marker.replace(tzinfo=dt.timezone.utc)
                reference_now = now_utc or dt.datetime.now(dt.timezone.utc)
                if reference_now.tzinfo is None:
                    reference_now = reference_now.replace(tzinfo=dt.timezone.utc)
                if marker.astimezone(dt.timezone.utc) > reference_now.astimezone(dt.timezone.utc) + dt.timedelta(minutes=1):
                    raise ValueError("status.json publish_attempt_at is in the future; refusing to trust clock-skewed snapshot")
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


def merge_json_data(name: str, local_raw: bytes, remote_raw: bytes, now_utc: dt.datetime | None = None) -> bytes:
    local = validate_json_data(name, local_raw, now_utc=now_utc)
    remote = validate_json_data(name, remote_raw, now_utc=now_utc)
    if name == "status.json":
        def timestamp_key(payload: dict[str, Any]) -> dt.datetime:
            value = payload.get("generated_at", "")
            stamp = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
            return stamp.astimezone(dt.timezone.utc)

        # Compare absolute instants, not ISO strings. A Tehran timestamp such
        # as 13:15+03:30 is later than 09:44Z even though its string sorts
        # lexicographically after/before timestamps inconsistently by offset.
        # On an exact-second tie, prefer the incoming (second) payload so a
        # post-sync status annotation with the same trusted second is not lost.
        winner = local if timestamp_key(local) > timestamp_key(remote) else remote
        return (json.dumps(winner, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    # Outage schedules are maps keyed by date. Keep the union; local values win
    # for same-day conflicts because local edits are the live control-plane input.
    merged = dict(remote)
    merged.update(local)
    return (json.dumps(dict(sorted(merged.items())), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def validate_sensor_filename_date(name: str, now_utc: dt.datetime) -> dt.date:
    """Validate the calendar date encoded in a sensor CSV name using trusted UTC."""
    match = SENSOR_NAME_RE.fullmatch(name or "")
    if not match:
        raise ValueError(f"unsupported sensor CSV filename: {name}")
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
    iran_now = now_utc.astimezone(iran_tz)
    file_date = dt.date.fromisoformat(match.group(2))
    if file_date > iran_now.date():
        raise ValueError(f"{name} is future-dated relative to trusted server time")
    return file_date


def validate_managed_file(
    name: str,
    raw: bytes,
    now_utc: dt.datetime | None = None,
    future_tolerance_seconds: int = 120,
) -> dict[str, Any]:
    if is_sensor_csv_name(name):
        rows = parse_sensor_csv(raw)
        if now_utc is not None:
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
            iran_now = now_utc.astimezone(iran_tz)
            file_date = validate_sensor_filename_date(name, now_utc)
            if file_date == iran_now.date():
                latest = max(dt.time.fromisoformat(row["time"]) for row in rows)
                latest_dt = dt.datetime.combine(file_date, latest, tzinfo=iran_tz)
                if latest_dt > iran_now + dt.timedelta(seconds=max(0, future_tolerance_seconds)):
                    raise ValueError(f"{name} contains a sample timestamp ahead of trusted server time")
        return {"rows": len(rows)}
    if name in {"status.json", "outage_schedule.json"}:
        payload = validate_json_data(name, raw, now_utc=now_utc)
        return {"rows": len(payload)}
    raise ValueError(f"unsupported managed file: {name}")


def build_manifest(
    files: dict[str, bytes],
    cached_manifest: dict[str, Any] | None = None,
    now_utc: dt.datetime | None = None,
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
        details = {"rows": cached_rows} if cache_is_valid else validate_managed_file(name, raw, now_utc=now_utc)
        entries[name] = {
            "sha256": sha256,
            "git_blob_sha": git_blob_sha(raw),
            "size_bytes": len(raw),
            **details,
        }
    return {
        "schema_version": 1,
        "generated_at": (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "file_count": len(entries),
        "files": entries,
    }
