import hashlib
import datetime as dt
import json

import pytest
import sync_core

from sync_core import (
    build_manifest,
    canonicalize_sensor_csv,
    git_blob_sha,
    merge_json_data,
    merge_sensor_csv,
    parse_sensor_csv,
    validate_json_data,
)


def test_sensor_csv_merge_preserves_unique_rows_from_both_sides():
    local = b"time,temperature,humidity\n12:00:00,23.5,40\n12:00:10,23.6,41\n"
    remote = b"time,temperature,humidity\n12:00:00,23.5,40\n12:00:20,23.7,42\n"
    merged, count = merge_sensor_csv(local, remote)
    rows = parse_sensor_csv(merged)
    assert count == 3
    assert [row["time"] for row in rows] == ["12:00:00", "12:00:10", "12:00:20"]


def test_sensor_csv_merge_does_not_drop_same_timestamp_with_different_values():
    local = b"time,temperature,humidity\n12:00:00,23.5,40\n"
    remote = b"time,temperature,humidity\n12:00:00,24.5,41\n"
    merged, count = merge_sensor_csv(local, remote)
    assert count == 2
    assert len(parse_sensor_csv(merged)) == 2


@pytest.mark.parametrize("raw", [
    b"",
    b"wrong,headers\n12:00:00,23,40\n",
    b"time,temperature,humidity\nnot-time,23,40\n",
    b"time,temperature,humidity\n12:00:00,101,40\n",
    b"time,temperature,humidity\n12:00:00,23,101\n",
])
def test_sensor_csv_rejects_corrupt_or_out_of_range_data(raw):
    with pytest.raises(ValueError):
        parse_sensor_csv(raw)


def test_outage_merge_unions_dates_and_local_wins_same_date():
    local = json.dumps({"2026-12-18": {"start": "15:00", "end": "17:00"}}, sort_keys=True).encode()
    remote = json.dumps({
        "2026-12-17": {"start": "13:00", "end": "15:00"},
        "2026-12-18": {"start": "11:00", "end": "13:00"},
    }, sort_keys=True).encode()
    merged = json.loads(merge_json_data("outage_schedule.json", local, remote))
    assert merged["2026-12-17"]["start"] == "13:00"
    assert merged["2026-12-18"]["start"] == "15:00"


def test_status_merge_keeps_newest_generated_at():
    local = json.dumps({"generated_at": "2026-12-18T10:00:00+03:30", "nodes": {"local": True}}).encode()
    remote = json.dumps({"generated_at": "2026-12-18T06:00:00Z", "nodes": {"remote": True}}).encode()
    merged = json.loads(merge_json_data("status.json", local, remote))
    assert merged["nodes"] == {"local": True}


def test_status_merge_compares_absolute_instants_across_timezones():
    local = json.dumps({"generated_at": "2026-12-23T13:15:15+03:30", "nodes": {"local": True}}).encode()
    remote = json.dumps({"generated_at": "2026-12-23T09:46:00Z", "nodes": {"remote": True}}).encode()
    merged = json.loads(merge_json_data("status.json", local, remote))
    assert merged["nodes"] == {"remote": True}


def test_manifest_contains_sha256_git_blob_sha_and_row_count():
    raw = b"time,temperature,humidity\n12:00:00,23,41\n"
    manifest = build_manifest({"esp32_1_2026-12-18.csv": raw})
    entry = manifest["files"]["esp32_1_2026-12-18.csv"]
    assert entry["sha256"] == hashlib.sha256(raw).hexdigest()
    assert entry["git_blob_sha"] == git_blob_sha(raw)
    assert entry["rows"] == 1


def test_outage_validator_rejects_invalid_duration():
    raw = json.dumps({"2026-12-18": {"start": "09:00", "end": "10:00"}}).encode()
    with pytest.raises(ValueError):
        validate_json_data("outage_schedule.json", raw)


def test_sensor_csv_parser_recovers_leading_nul_bytes_in_time_field():
    damaged = b"time,temperature,humidity\n\x00\x00\x0012:00:00,23.5,40\n"
    rows = parse_sensor_csv(damaged)
    assert rows == [{"time": "12:00:00", "temperature": 23.5, "humidity": 40.0}]
    assert canonicalize_sensor_csv(damaged) == b"time,temperature,humidity\n12:00:00,23.50,40.00\n"


def test_manifest_reuses_row_count_for_exact_previously_validated_file(monkeypatch):
    raw = b"time,temperature,humidity\n12:00:00,23,41\n"
    first = build_manifest({"esp32_1_2026-12-18.csv": raw})

    def fail_if_revalidated(_name, _raw):
        raise AssertionError("unchanged manifest-backed file should not be parsed again")

    monkeypatch.setattr(sync_core, "validate_managed_file", fail_if_revalidated)
    second = build_manifest({"esp32_1_2026-12-18.csv": raw}, cached_manifest=first)
    assert second["files"] == first["files"]


def test_manifest_revalidates_file_when_hash_changes(monkeypatch):
    first_raw = b"time,temperature,humidity\n12:00:00,23,41\n"
    changed_raw = b"time,temperature,humidity\n12:00:00,24,41\n"
    first = build_manifest({"esp32_1_2026-12-18.csv": first_raw})
    second = build_manifest({"esp32_1_2026-12-18.csv": changed_raw}, cached_manifest=first)
    assert second["files"]["esp32_1_2026-12-18.csv"]["sha256"] != first["files"]["esp32_1_2026-12-18.csv"]["sha256"]
    assert second["files"]["esp32_1_2026-12-18.csv"]["rows"] == 1


def test_status_snapshot_with_future_timestamp_is_rejected():
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).isoformat()
    raw = json.dumps({"generated_at": future, "nodes": {}, "server": {}}).encode()
    with pytest.raises(ValueError, match="in the future"):
        validate_json_data("status.json", raw)


def test_status_snapshot_with_future_timestamp_is_not_mergeable():
    local = json.dumps({"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "nodes": {"local": True}}).encode()
    remote = json.dumps({"generated_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).isoformat(), "nodes": {"stale": True}}).encode()
    with pytest.raises(ValueError, match="in the future"):
        merge_json_data("status.json", local, remote)


def test_status_snapshot_rejects_future_publish_attempt_marker():
    now = dt.datetime.now(dt.timezone.utc)
    raw = json.dumps({
        "generated_at": now.isoformat(),
        "nodes": {},
        "server": {"publish_attempt_at": (now + dt.timedelta(days=1)).isoformat()},
    }).encode()
    with pytest.raises(ValueError, match="publish_attempt_at is in the future"):
        validate_json_data("status.json", raw)


def test_managed_sensor_file_rejects_future_dates_using_injected_trusted_time():
    import datetime as dt
    import pytest
    from sync_core import validate_managed_file

    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    valid_csv = b"time,temperature,humidity\n12:00:00,23.5,45.0\n"
    with pytest.raises(ValueError, match="future-dated"):
        validate_managed_file("esp32_s3_2026-12-24.csv", valid_csv, now_utc=now)
    with pytest.raises(ValueError, match="ahead of trusted server time"):
        validate_managed_file("esp32_s3_2026-12-23.csv", valid_csv, now_utc=now)


def test_timestamp_conflict_summary_reports_but_preserves_ambiguous_values():
    rows = [
        {"time": "12:00:00", "temperature": 23.5, "humidity": 40.0},
        {"time": "12:00:00", "temperature": 24.5, "humidity": 41.0},
        {"time": "12:00:10", "temperature": 23.6, "humidity": 40.2},
        {"time": "12:00:10", "temperature": 23.6, "humidity": 40.2},
    ]
    assert sync_core.summarize_timestamp_conflicts(rows) == {
        "conflicting_timestamps": 1,
        "conflicting_rows": 2,
    }
    # Reporting the collision is read-only; serialization still retains both
    # distinct samples and never picks a guessed winner.
    raw = sync_core.serialize_sensor_rows(rows)
    assert len(sync_core.parse_sensor_csv(raw)) == 3
