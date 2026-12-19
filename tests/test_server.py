from __future__ import annotations

import io

import pytest

import server


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    server.app.config.update(TESTING=True, MAX_CONTENT_LENGTH=server.MAX_UPLOAD_BYTES + 1024 * 1024)
    return server.app.test_client()


def test_health_has_version_and_timezone(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert data["timezone"] == "Asia/Tehran"
    assert data["version"] == "4.9.0"


def test_sensor_payload_accepts_supported_firmware_keys():
    assert server.normalize_sensor_payload({"temp": 23.4, "humidity": 41}) == (23.4, 41.0)
    assert server.normalize_sensor_payload({"temperature": 22, "humidity": 50}) == (22.0, 50.0)


@pytest.mark.parametrize("payload", [
    None,
    {"temp": "bad", "humidity": 50},
    {"temp": 105, "humidity": 50},
    {"temp": 23, "humidity": 130},
    {"temp": float("nan"), "humidity": 50},
])
def test_sensor_payload_rejects_invalid_readings(payload):
    with pytest.raises((ValueError, TypeError)):
        server.normalize_sensor_payload(payload)


def test_outage_cycle_uses_valid_slots_and_skips_friday():
    generated = server.generate_schedule(server.dt.date(2026, 10, 19), 13, span=10)
    assert "2026-10-23" not in generated  # Friday
    assert generated["2026-10-19"] == {"start": "13:00", "end": "15:00"}
    for date_value, item in generated.items():
        assert server.minutes_of(item["end"]) - server.minutes_of(item["start"]) == 120
        assert server.dt.date.fromisoformat(date_value).weekday() != 4


def test_data_api_validates_board_and_date(client):
    assert client.get("/api/data?board=unknown&date=2026-10-20").status_code == 400
    assert client.get("/api/data?board=esp32_1&date=not-a-date").status_code == 400


def test_upload_valid_sensor_csv_and_download_it(client):
    csv_bytes = b"time,temperature,humidity\n12:00:00,23.5,45.0\n12:00:10,23.6,45.2\n"
    response = client.post("/api/upload", data={"file": (io.BytesIO(csv_bytes), "esp32_1_2026-10-20.csv")}, content_type="multipart/form-data")
    assert response.status_code == 201
    assert response.get_json()["name"] == "esp32_1_2026-10-20.csv"
    listing = client.get("/api/files").get_json()
    assert listing["count"] == 1
    download = client.get("/api/download?name=esp32_1_2026-10-20.csv")
    assert download.status_code == 200
    assert b"23.5" in download.data


def test_upload_rejects_unsafe_filename_and_bad_csv(client):
    unsafe = client.post("/api/upload", data={"file": (io.BytesIO(b"time,temperature,humidity\n12:00:00,20,40\n"), "../../secret.csv")}, content_type="multipart/form-data")
    assert unsafe.status_code == 400
    invalid = client.post("/api/upload", data={"file": (io.BytesIO(b"not,a,sensor,csv\nfoo,bar\n"), "esp32_s3_2026-10-20.csv")}, content_type="multipart/form-data")
    assert invalid.status_code == 400


def test_overwrite_requires_explicit_flag(client):
    name = "esp32_1_2026-10-20.csv"
    valid = b"time,temperature,humidity\n12:00:00,23.5,45.0\n"
    first = client.post("/api/upload", data={"file": (io.BytesIO(valid), name)}, content_type="multipart/form-data")
    second = client.post("/api/upload", data={"file": (io.BytesIO(valid), name)}, content_type="multipart/form-data")
    third = client.post("/api/upload", data={"overwrite": "true", "file": (io.BytesIO(valid), name)}, content_type="multipart/form-data")
    assert first.status_code == 201
    assert second.status_code == 409
    assert third.status_code == 201


def test_delete_only_allows_sensor_csv_files(client):
    name = "esp32_1_2026-10-20.csv"
    (server.DATA_DIR / name).write_text("time,temperature,humidity\n12:00:00,23,40\n", encoding="utf-8")
    denied = client.delete("/api/files/outage_schedule.json")
    allowed = client.delete(f"/api/files/{name}")
    assert denied.status_code == 400
    assert allowed.status_code == 200
    assert not (server.DATA_DIR / name).exists()


def test_remote_mutations_require_admin_key(client, monkeypatch):
    monkeypatch.setattr(server, "API_ADMIN_KEY", "test-long-admin-key")
    data = {"file": (io.BytesIO(b"time,temperature,humidity\n12:00:00,23,40\n"), "esp32_1_2026-10-20.csv")}
    denied = client.post("/api/upload", data=data, content_type="multipart/form-data", environ_base={"REMOTE_ADDR": "192.168.1.45"})
    assert denied.status_code == 403
    data = {"file": (io.BytesIO(b"time,temperature,humidity\n12:00:00,23,40\n"), "esp32_1_2026-10-20.csv")}
    allowed = client.post("/api/upload", data=data, content_type="multipart/form-data", headers={"X-Admin-Key": "test-long-admin-key"}, environ_base={"REMOTE_ADDR": "192.168.1.45"})
    assert allowed.status_code == 201


def test_public_data_route_only_serves_allowed_data_files(client, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    (tmp_path / "private.txt").write_text("not public", encoding="utf-8")
    (tmp_path / "esp32_1_2026-10-20.csv").write_text(
        "time,temperature,humidity\n12:00:00,23,40\n", encoding="utf-8"
    )
    assert client.get("/data/private.txt").status_code == 404
    assert client.get("/data/esp32_1_2026-10-20.csv").status_code == 200


def test_market_snapshot_validator_accepts_compact_schema():
    payload = {
        "v": 1,
        "updated_at": "2026-11-24T12:00:00Z",
        "usd_toman": 1_000_000,
        "gold18k_toman": 50_000_000,
        "usd_stale": False,
        "gold_stale": True,
        "ignored_extra": "not passed to boards",
    }
    normalized = server.validate_market_snapshot(payload)
    assert normalized["usd_toman"] == 1_000_000
    assert normalized["gold_stale"] is True
    assert normalized["source_timestamp"] == payload["updated_at"]
    assert "ignored_extra" not in normalized


@pytest.mark.parametrize("payload", [
    {"v": 2, "updated_at": "2026-11-24T12:00:00Z", "usd_toman": 10, "gold18k_toman": 20},
    {"v": 1, "updated_at": "2026-11-24T12:00:00Z", "usd_toman": 0, "gold18k_toman": 20},
    {"v": 1, "updated_at": "2026-11-24T12:00:00Z", "usd_toman": 10, "gold18k_toman": True},
    {"v": 1, "updated_at": "", "usd_toman": 10, "gold18k_toman": 20},
    {"v": 1, "updated_at": "not-a-timestamp", "usd_toman": 10, "gold18k_toman": 20},
])
def test_market_snapshot_validator_rejects_bad_payloads(payload):
    with pytest.raises(ValueError):
        server.validate_market_snapshot(payload)


def test_market_normalizer_accepts_arzpulse_latest_and_converts_irr_to_toman(monkeypatch):
    monkeypatch.setattr(server, "MARKET_MAX_AGE_SECONDS", 900)
    source = {
        "dollarPrice": 2_900_000,
        "gold18K": 249_000_000,
        "timestamp": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "derivedStale": {"dollar": False, "gold18K": False},
    }
    result = server._normalize_market_document(source)
    assert result["usd_toman"] == 290_000
    assert result["gold18k_toman"] == 24_900_000
    assert result["usd_stale"] is False
    assert result["gold_stale"] is False


def test_market_normalizer_marks_old_arzpulse_source_as_stale(monkeypatch):
    monkeypatch.setattr(server, "MARKET_MAX_AGE_SECONDS", 900)
    old_time = server.dt.datetime.now(server.dt.timezone.utc) - server.dt.timedelta(minutes=20)
    source = {
        "dollarPrice": 2_900_000,
        "gold18K": 249_000_000,
        "timestamp": old_time.isoformat().replace("+00:00", "Z"),
        "derivedStale": {"dollar": False, "gold18K": False},
    }
    result = server._normalize_market_document(source)
    assert result["usd_stale"] is True
    assert result["gold_stale"] is True


def test_market_decoder_accepts_github_contents_base64_envelope():
    import base64
    import json
    payload = {"v": 1, "updated_at": "2026-11-24T12:00:00Z", "usd_toman": 10, "gold18k_toman": 20}
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    envelope = json.dumps({"encoding": "base64", "content": encoded}).encode()
    decoded = server._decode_market_document(envelope, "https://api.github.com/repos/x/y/contents/a.json")
    assert decoded["usd_toman"] == 10


def test_market_cache_seeds_from_repository_market_file(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    seed_root = tmp_path / "project"
    market_dir = seed_root / "market"
    market_dir.mkdir(parents=True)
    payload = {
        "v": 1,
        "updated_at": "2026-11-24T12:00:00Z",
        "usd_toman": 290_000,
        "gold18k_toman": 24_900_000,
        "usd_stale": False,
        "gold_stale": False,
    }
    (market_dir / "esp32.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(server, "BASE_DIR", seed_root)
    monkeypatch.setattr(server, "ASSET_DIR", seed_root)
    monkeypatch.setattr(server, "MARKET_CACHE_FILE", seed_root / "data" / "market_snapshot_cache.json")
    monkeypatch.setattr(server, "market_snapshot", None)
    assert server.load_market_cache() is True
    assert server.market_snapshot["usd_toman"] == 290_000
    assert server.market_snapshot_source == "market/esp32.json (bundled seed)"


def test_market_endpoint_returns_503_until_cache_is_ready(client, monkeypatch):
    monkeypatch.setattr(server, "market_snapshot", None)
    monkeypatch.setattr(server, "market_snapshot_error", "not fetched yet")
    response = client.get("/api/market")
    assert response.status_code == 503
    assert response.get_json()["error"] == "market_snapshot_not_ready"


def test_market_endpoint_serves_compact_cached_payload(client, monkeypatch):
    payload = {
        "v": 1,
        "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "usd_toman": 1_000_000,
        "gold18k_toman": 50_000_000,
        "usd_stale": False,
        "gold_stale": False,
    }
    monkeypatch.setattr(server, "market_snapshot", payload)
    monkeypatch.setattr(server, "market_snapshot_fetched_at", server.time.time())
    response = client.get("/api/market")
    assert response.status_code == 200
    assert response.get_json() == payload
    assert response.headers["Cache-Control"].startswith("no-store")


def test_market_endpoint_marks_old_source_as_stale(client, monkeypatch):
    old_time = server.dt.datetime.now(server.dt.timezone.utc) - server.dt.timedelta(
        seconds=server.MARKET_MAX_AGE_SECONDS + 5
    )
    payload = {
        "v": 1,
        "updated_at": old_time.isoformat().replace("+00:00", "Z"),
        "usd_toman": 1_000_000,
        "gold18k_toman": 50_000_000,
        "usd_stale": False,
        "gold_stale": False,
    }
    monkeypatch.setattr(server, "market_snapshot", payload)
    monkeypatch.setattr(server, "market_snapshot_fetched_at", server.time.time())
    response = client.get("/api/market")
    assert response.status_code == 200
    result = response.get_json()
    assert result["usd_stale"] is True
    assert result["gold_stale"] is True


def test_market_refresh_keeps_last_good_cache_on_failure(monkeypatch):
    old_payload = {
        "v": 1,
        "updated_at": "2026-11-24T11:00:00Z",
        "usd_toman": 900_000,
        "gold18k_toman": 45_000_000,
        "usd_stale": False,
        "gold_stale": False,
    }
    monkeypatch.setattr(server, "market_snapshot", old_payload.copy())

    def fail_request(*args, **kwargs):
        raise server.requests.Timeout("simulated timeout")

    monkeypatch.setattr(server.requests, "get", fail_request)
    assert server.refresh_market_snapshot_once() is False
    assert server.market_snapshot == old_payload
    assert "No valid price source responded" in server.market_snapshot_error
    assert any("simulated timeout" in item["detail"] for item in server.market_source_checks)


def test_market_refresh_accepts_valid_stale_repository_prices_and_marks_them_stale(monkeypatch, tmp_path):
    import json
    old_time = server.dt.datetime.now(server.dt.timezone.utc) - server.dt.timedelta(hours=3)
    payload = {
        "v": 1,
        "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source_timestamp": old_time.isoformat().replace("+00:00", "Z"),
        "usd_toman": 291_993,
        "gold18k_toman": 25_783_573,
        "usd_stale": False,
        "gold_stale": False,
    }
    raw = json.dumps(payload).encode("utf-8")

    class FakeResponse:
        def __init__(self):
            self.headers = {"Content-Length": str(len(raw))}
            self.raw = io.BytesIO(raw)
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def raise_for_status(self): return None

    monkeypatch.setattr(server, "MARKET_SOURCE_URLS", ["https://raw.githubusercontent.com/mehrdadmb2/PySmartHome-PC/main/market/esp32.json"])
    monkeypatch.setattr(server.requests, "get", lambda *args, **kwargs: FakeResponse())
    monkeypatch.setattr(server, "MARKET_CACHE_FILE", tmp_path / "market_cache.json")

    assert server.refresh_market_snapshot_once() is True
    assert server.market_snapshot["usd_toman"] == 291_993
    assert server.market_snapshot["gold18k_toman"] == 25_783_573
    assert server.market_snapshot["usd_stale"] is True
    assert server.market_snapshot["gold_stale"] is True
    assert server.market_last_result_state == "stale"
    assert server.market_consecutive_failures == 0
    assert server.market_source_checks[0]["state"] == "stale"
    assert server.MARKET_CACHE_FILE.is_file()


def test_quiet_runtime_filter_hides_sync_internals_but_keeps_user_events():
    import logging
    hidden = logging.LogRecord("pysmarthome", logging.INFO, "server.py", 1, "Preparing repository transaction", (), None)
    hidden.category = "SYNC"
    visible = logging.LogRecord("pysmarthome", logging.INFO, "server.py", 1, "GitHub sync successful • 2 daily sensor file(s)", (), None)
    visible.category = "SYNC"
    poll = logging.LogRecord("pysmarthome", logging.INFO, "server.py", 1, "Room 1 → 25.8°C / 39%", (), None)
    poll.category = "POLL"
    warning = logging.LogRecord("pysmarthome", logging.WARNING, "server.py", 1, "GitHub sync failed", (), None)
    warning.category = "SYNC"
    audit_detail = logging.LogRecord("pysmarthome", logging.INFO, "sync_engine.py", 1, "Weekly full-history reconciliation starting", (), None)
    audit_detail.category = "AUDIT"
    assert server.quiet_runtime_filter.filter(hidden) is False
    assert server.quiet_runtime_filter.filter(visible) is True
    assert server.quiet_runtime_filter.filter(poll) is True
    assert server.quiet_runtime_filter.filter(warning) is True
    assert server.quiet_runtime_filter.filter(audit_detail) is False


def test_market_endpoint_records_individual_board_stale_price_delivery(client, monkeypatch):
    board = "esp32_1"
    config = server.BOARDS[board]
    board_ip = server.urlparse(config["url"]).hostname
    old_time = server.dt.datetime.now(server.dt.timezone.utc) - server.dt.timedelta(hours=2)
    payload = {
        "v": 1, "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source_timestamp": old_time.isoformat().replace("+00:00", "Z"),
        "usd_toman": 291_993, "gold18k_toman": 25_783_573,
        "usd_stale": True, "gold_stale": True,
    }
    monkeypatch.setattr(server, "market_snapshot", payload)
    monkeypatch.setattr(server, "market_snapshot_fetched_at", server.time.time())
    response = client.get("/api/market", headers={"User-Agent": "PySmartHome-PC/4.9.0 ESP32-market-client"}, environ_base={"REMOTE_ADDR": board_ip})
    assert response.status_code == 200
    assert response.get_json()["usd_toman"] == 291_993
    assert server.market_device_health[board]["last_state"] == "stale"
    assert server.market_device_health[board]["last_usd_toman"] == 291_993
    assert server.market_device_health[board]["last_served_at"]


def test_market_refresh_updates_cache_from_small_json(monkeypatch):
    import json

    payload = {
        "v": 1,
        "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "usd_toman": 1_100_000,
        "gold18k_toman": 55_000_000,
        "usd_stale": False,
        "gold_stale": False,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    class FakeResponse:
        def __init__(self):
            self.headers = {"Content-Length": str(len(raw))}
            self.raw = io.BytesIO(raw)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def raise_for_status(self):
            return None

    monkeypatch.setattr(server.requests, "get", lambda *args, **kwargs: FakeResponse())
    assert server.refresh_market_snapshot_once() is True
    assert server.market_snapshot["usd_toman"] == payload["usd_toman"]
    assert server.market_snapshot["gold18k_toman"] == payload["gold18k_toman"]
    assert server.market_snapshot["source_timestamp"] == payload["updated_at"]
    assert server.market_snapshot_fetched_at > 0


def test_diagnostics_exposes_required_worker_cadence_and_data_inventory(client, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    sample = tmp_path / "esp32_1_2026-12-18.csv"
    sample.write_text("time,temperature,humidity\n12:00:00,24.5,40.0\n", encoding="utf-8")
    response = client.get("/api/diagnostics")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["poll_interval_seconds"] == 10
    assert payload["publish_interval_seconds"] == 300
    assert payload["full_audit_interval_seconds"] == 604800
    assert payload["data_file_count"] >= 1
    assert payload["data_bytes"] >= sample.stat().st_size
    assert "sensor_health" in payload and "esp32_1" in payload["sensor_health"]
    assert "market_devices" in payload and "esp32_1" in payload["market_devices"]
    assert "market_source_checks" in payload
    assert "market_prices" in payload


def test_server_logs_endpoint_returns_bounded_structured_events(client):
    response = client.get("/api/logs?after=0&limit=5")
    assert response.status_code == 200
    payload = response.get_json()
    assert len(payload["logs"]) <= 5
    assert isinstance(payload["latest_id"], int)
    for row in payload["logs"]:
        assert {"id", "timestamp", "level", "category", "message"} <= set(row)


def test_busy_sync_does_not_clear_another_workers_running_state(monkeypatch):
    monkeypatch.setattr(server, "GITHUB_TOKEN", "test-token")
    previous = server.runtime.get("sync_in_progress", False)
    previous_started = server.runtime.get("sync_started_at")
    assert server.sync_lock.acquire(blocking=False)
    try:
        server.runtime["sync_in_progress"] = True
        server.runtime["sync_started_at"] = "2026-12-18T12:00:00+03:30"
        assert server.publish_to_github_once() is False
        assert server.runtime["sync_in_progress"] is True
        assert server.runtime["sync_started_at"] == "2026-12-18T12:00:00+03:30"
    finally:
        server.sync_lock.release()
        server.runtime["sync_in_progress"] = previous
        server.runtime["sync_started_at"] = previous_started


def test_esp32_market_fetch_is_recorded_in_server_log(client, monkeypatch):
    payload = {
        "v": 1,
        "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "usd_toman": 300000,
        "gold18k_toman": 26000000,
        "usd_stale": False,
        "gold_stale": False,
    }
    monkeypatch.setattr(server, "market_snapshot", payload)
    monkeypatch.setattr(server, "market_snapshot_fetched_at", server.time.time())
    response = client.get("/api/market", headers={"User-Agent": "PySmartHome-PC/4.9.0 ESP32-market-client"})
    assert response.status_code == 200
    logs = client.get("/api/logs?after=0&limit=1000").get_json()["logs"]
    assert any(row["category"] == "MARKET" and "received fresh prices" in row["message"] for row in logs)


def test_public_status_includes_separate_snapshot_and_sensor_cadence_metadata(client, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "STATUS_FILE", tmp_path / "status.json")
    path = tmp_path / f"esp32_1_{server.today().isoformat()}.csv"
    path.write_text("time,temperature,humidity\n12:00:00,24.5,40.0\n", encoding="utf-8")
    snapshot = server.build_status_snapshot()
    assert snapshot["server"]["poll_interval_seconds"] == 10
    assert snapshot["server"]["publish_interval_seconds"] == 300
    assert snapshot["server"]["active_day"] == server.today().isoformat()
    assert path.name in snapshot["server"]["active_day_files"]
    assert snapshot["generated_at"] == snapshot["server"]["snapshot_created_at"]


def test_market_endpoint_logs_sensor_fetch_success(client, monkeypatch):
    payload = {
        "v": 1,
        "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "usd_toman": 1_000_000,
        "gold18k_toman": 50_000_000,
        "usd_stale": False,
        "gold_stale": False,
    }
    monkeypatch.setattr(server, "market_snapshot", payload)
    monkeypatch.setattr(server, "market_snapshot_fetched_at", server.time.time())
    before = server.log_buffer.snapshot()["latest_id"]
    response = client.get("/api/market", headers={"User-Agent": "PySmartHome-PC/4.9.0 ESP32-market-client"})
    assert response.status_code == 200
    assert server.runtime["market_sensor_requests"] >= 1
    assert server.runtime["market_sensor_successes"] >= 1
    entries = server.log_buffer.snapshot(after_id=before)["logs"]
    assert any("received fresh prices" in item["message"] for item in entries)


def test_market_endpoint_logs_sensor_fetch_when_cache_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(server, "market_snapshot", None)
    monkeypatch.setattr(server, "market_snapshot_error", "source unavailable")
    before = server.log_buffer.snapshot()["latest_id"]
    response = client.get("/api/market", headers={"User-Agent": "PySmartHome-PC/4.9.0 ESP32-market-client"})
    assert response.status_code == 503
    assert server.runtime["market_sensor_failures"] >= 1
    entries = server.log_buffer.snapshot(after_id=before)["logs"]
    assert any("Prices unavailable to" in item["message"] for item in entries)


def test_market_snapshot_uses_upstream_source_timestamp_not_download_time(monkeypatch):
    monkeypatch.setattr(server, "MARKET_MAX_SOURCE_AGE_SECONDS", 1200)
    payload = {
        "v": 1,
        "updated_at": server.dt.datetime.now(server.dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source_timestamp": (server.dt.datetime.now(server.dt.timezone.utc) - server.dt.timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
        "usd_toman": 100000,
        "gold18k_toman": 20000000,
        "usd_stale": False,
        "gold_stale": False,
    }
    normalized = server.validate_market_snapshot(payload)
    assert normalized["usd_stale"] is True
    assert normalized["gold_stale"] is True
    assert normalized["source_age_seconds"] >= 3 * 3600 - 5


def test_market_refresh_rejects_stale_primary_and_uses_fresh_fallback(monkeypatch):
    import json
    now = server.dt.datetime.now(server.dt.timezone.utc)
    stale = {
        "v": 1,
        "updated_at": now.isoformat().replace("+00:00", "Z"),
        "source_timestamp": (now - server.dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        "usd_toman": 100000,
        "gold18k_toman": 20000000,
        "usd_stale": False,
        "gold_stale": False,
    }
    fresh = {
        "dollarPrice": 2900000,
        "gold18K": 249000000,
        "timestamp": now.isoformat().replace("+00:00", "Z"),
        "derivedStale": {"dollar": False, "gold18K": False},
    }
    calls = []
    class FakeResponse:
        def __init__(self, value):
            raw = json.dumps(value).encode("utf-8")
            self.headers = {"Content-Length": str(len(raw))}
            self.raw = io.BytesIO(raw)
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def raise_for_status(self): return None
    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResponse(stale if len(calls) == 1 else fresh)
    monkeypatch.setattr(server, "MARKET_SOURCE_URLS", ["https://primary.invalid/market.json", "https://fallback.invalid/latest.json"])
    monkeypatch.setattr(server.requests, "get", fake_get)
    assert server.refresh_market_snapshot_once() is True
    assert calls == ["https://primary.invalid/market.json", "https://fallback.invalid/latest.json"]
    assert server.market_snapshot["usd_toman"] == 290000
    assert server.market_snapshot["usd_stale"] is False
