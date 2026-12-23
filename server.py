#!/usr/bin/env python3
"""PySmartHome-PC - resilient local smart-home dashboard server.

One shared frontend is served locally and also committed to GitHub Pages.
The `data/` directory is the only runtime data directory.
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import json
import logging
import math
import os
import re
import random
import hmac
import ipaddress
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlparse
from typing import Any

import requests
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.utils import secure_filename

from sync_engine import GitHubSyncEngine
from sync_core import canonicalize_sensor_csv, parse_sensor_csv, validate_managed_file
from trusted_clock import TrustedClock
from repo_audit import audit_repository_files

# In a PyInstaller build, persistent data/config belongs beside the executable,
# while immutable application assets live in the bundled resource directory.
FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
ASSET_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR)).resolve()
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOADED_ENV_KEYS: set[str] = set()


def load_local_env(path: Path) -> None:
    """Read a tiny .env file without overriding explicitly exported variables."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key.replace("_", "").isalnum() and key not in os.environ:
            os.environ[key] = value
            LOADED_ENV_KEYS.add(key)


def looks_like_placeholder_secret(value: str) -> bool:
    candidate = (value or "").strip()
    lowered = candidate.lower()
    if not candidate or "your_" in lowered or "placeholder" in lowered or lowered.startswith("replace_"):
        return True
    if lowered.startswith("ghp_") and set(candidate[4:]) <= {"x", "X"}:
        return True
    if lowered.startswith("github_pat_") and set(candidate.split("_", 2)[-1]) <= {"x", "X"}:
        return True
    return False


def local_config_value(key: str) -> str:
    """Read a named value from the git-ignored legacy config.txt, if present."""
    try:
        lines = (BASE_DIR / "config.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition(" ")
        if sep and name.strip().lower() == key.lower():
            candidate = value.strip().strip('"').strip("'")
            if candidate and not looks_like_placeholder_secret(candidate):
                return candidate
    return ""


load_local_env(BASE_DIR / ".env")


def env_int(name: str, default: int, minimum: int, maximum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        value = default
    value = max(minimum, value)
    return min(maximum, value) if maximum is not None else value


def env_float(name: str, default: float, minimum: float, maximum: float | None = None) -> float:
    try:
        value = float(os.getenv(name, str(default)).strip())
        if not math.isfinite(value):
            value = default
    except (TypeError, ValueError):
        value = default
    value = max(minimum, value)
    return min(maximum, value) if maximum is not None else value

# ----------------------------- configuration --------------------------------
# ESP32 nodes must reach the PC over the trusted home LAN. LAN binding is
# enabled by default for this hardware profile; Windows Firewall must restrict
# inbound TCP/5000 to the Private profile + LocalSubnet. Set
# PYSMART_HOME_LAN_ACCESS=0 to restore loopback-only mode.
def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "enabled"}

LAN_ACCESS_ENABLED = env_bool("PYSMART_HOME_LAN_ACCESS", True)
_requested_host = os.getenv("PYSMART_HOME_HOST", "").strip()
if LAN_ACCESS_ENABLED:
    HOST = _requested_host if _requested_host and _requested_host not in {"127.0.0.1", "localhost", "::1"} else "0.0.0.0"
else:
    HOST = _requested_host if _requested_host and _requested_host not in {"0.0.0.0", "::"} else "127.0.0.1"
PORT = env_int("PYSMART_HOME_PORT", 5000, 1, 65535)
# Required operating cadence: sensor samples every 10 seconds and GitHub sync every 5 minutes.
# These are intentionally fixed so stale .env values cannot silently slow telemetry.
POLL_INTERVAL = 10
PUBLISH_INTERVAL = 300
FULL_AUDIT_INTERVAL = 7 * 24 * 60 * 60
NODE_TIMEOUT = env_int("PYSMART_HOME_NODE_TIMEOUT", 45, 20, 86400)
HTTP_TIMEOUT = env_int("PYSMART_HOME_HTTP_TIMEOUT", 4, 1, 60)
# Market providers are deliberately contacted no more than once every five minutes.
# This is a fixed safety interval; sensor polling remains independent.
MARKET_REFRESH_SECONDS = 300
MARKET_MAX_SOURCE_AGE_SECONDS = env_int("PYSMART_MARKET_MAX_SOURCE_AGE_SECONDS", 1200, 60, 86400)
MARKET_HTTP_TIMEOUT = env_int("PYSMART_MARKET_HTTP_TIMEOUT", 5, 3, 20)
MARKET_CONNECT_TIMEOUT = env_int("PYSMART_MARKET_CONNECT_TIMEOUT", 2, 1, 10)
MARKET_MAX_AGE_SECONDS = env_int("PYSMART_MARKET_MAX_AGE_SECONDS", 1200, 60, 86400)
# The primary endpoint is GitHub's Contents API for the exact compact file.
# It is intentionally first: the PC's GitHub Contents API sync already uses
# api.github.com, while raw.githubusercontent.com may be blocked or slow on
# some networks. Each fallback still targets a *file*, never a /tree/ directory.
MARKET_API_URL = "https://api.github.com/repos/mehrdadmb2/PySmartHome-PC/contents/market/esp32.json?ref=main"
MARKET_SOURCE_URL = os.getenv(
    "PYSMART_MARKET_SOURCE_URL",
    "https://raw.githubusercontent.com/mehrdadmb2/PySmartHome-PC/main/market/esp32.json",
).strip() or "https://raw.githubusercontent.com/mehrdadmb2/PySmartHome-PC/main/market/esp32.json"
_DEFAULT_MARKET_URLS = (
    MARKET_API_URL,
    "https://raw.githubusercontent.com/mehrdadmb2/PySmartHome-PC/main/market/esp32.json",
    "https://cdn.jsdelivr.net/gh/mehrdadmb2/PySmartHome-PC@main/market/esp32.json",
    "https://api.github.com/repos/mehrdadmb2/ArzPulse/contents/docs/data/latest.json?ref=main",
    "https://raw.githubusercontent.com/mehrdadmb2/ArzPulse/main/docs/data/latest.json",
    "https://cdn.jsdelivr.net/gh/mehrdadmb2/ArzPulse@main/docs/data/latest.json",
    "https://mehrdadmb2.github.io/ArzPulse/data/latest.json",
)
MARKET_SOURCE_URLS: list[str] = []
for _url in (
    MARKET_SOURCE_URL,
    "https://raw.githubusercontent.com/mehrdadmb2/PySmartHome-PC/main/market/esp32.json",
    "https://cdn.jsdelivr.net/gh/mehrdadmb2/PySmartHome-PC@main/market/esp32.json",
    MARKET_API_URL,
):
    if _url and _url not in MARKET_SOURCE_URLS:
        MARKET_SOURCE_URLS.append(_url)
for _url in os.getenv("PYSMART_MARKET_FALLBACK_URLS", "").split(","):
    _url = _url.strip()
    # This was an incorrect Pages fallback: PySmartHome Pages serves the site,
    # not necessarily the repository-root market folder. Never retry it.
    if "mehrdadmb2.github.io/PySmartHome-PC/market/" in _url:
        continue
    if _url and _url not in MARKET_SOURCE_URLS:
        MARKET_SOURCE_URLS.append(_url)
for _url in _DEFAULT_MARKET_URLS:
    if _url and _url not in MARKET_SOURCE_URLS:
        MARKET_SOURCE_URLS.append(_url)
MARKET_CACHE_FILE = DATA_DIR / "market_snapshot_cache.json"
TEMP_ALERT_THRESHOLD = env_float("PYSMART_TEMP_ALERT", 35.0, -40.0, 100.0)
API_ADMIN_KEY = os.getenv("PYSMART_HOME_ADMIN_KEY", "").strip()
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
SENSOR_CSV_RE = re.compile(r"^(esp32_1|esp32_s3)_([0-9]{4}-[0-9]{2}-[0-9]{2})\.csv$")

ESP32_HUB_URL = os.getenv("PYSMART_ESP32_1_URL", "http://192.168.1.119/api/status")
ESP32_S3_URL = os.getenv("PYSMART_ESP32_S3_URL", "http://192.168.1.115/api/status")

GITHUB_USER = os.getenv("PYSMART_GITHUB_USER", "mehrdadmb2")
GITHUB_REPO = os.getenv("PYSMART_GITHUB_REPO", "PySmartHome-PC")
GITHUB_BRANCH = os.getenv("PYSMART_GITHUB_BRANCH", "main")
_env_github_token = os.getenv("PYSMART_GITHUB_TOKEN", "").strip()
_config_github_token = local_config_value("token") if looks_like_placeholder_secret(_env_github_token) else ""
if not looks_like_placeholder_secret(_env_github_token):
    GITHUB_TOKEN = _env_github_token
    GITHUB_TOKEN_SOURCE = "project .env" if "PYSMART_GITHUB_TOKEN" in LOADED_ENV_KEYS else "process environment"
elif not looks_like_placeholder_secret(_config_github_token):
    GITHUB_TOKEN = _config_github_token
    GITHUB_TOKEN_SOURCE = "config.txt"
else:
    GITHUB_TOKEN = ""
    GITHUB_TOKEN_SOURCE = "not configured"

BOARDS = {
    "esp32_1": {"name": "Room 1 • Hub", "short": "Room 1", "url": ESP32_HUB_URL, "node_id": "esp32_hub"},
    "esp32_s3": {"name": "Room 2 • Sensor S3", "short": "Room 2", "url": ESP32_S3_URL, "node_id": "esp32_s3"},
}

# Iran uses UTC+03:30. This fixed offset is intentional: it avoids host OS
# timezone database differences and matches current Iran civil time.
IRAN_TZ = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
TRUSTED_CLOCK = TrustedClock(refresh_seconds=300, max_holdover_seconds=24 * 60 * 60)
OUTAGE_FILE = DATA_DIR / "outage_schedule.json"
STATUS_FILE = DATA_DIR / "status.json"
SYNC_MANIFEST_FILE = DATA_DIR / "sync_manifest.json"
SYNC_STATE_FILE = DATA_DIR / ".sync-state.json"
REPO_AUDIT_STATE_FILE = DATA_DIR / "repo_audit_state.json"

# Outages are 2 hours, on a rolling 09:00..21:00 six-slot cycle.
SLOTS = (9, 11, 13, 15, 17, 19)
OUTAGE_DURATION_MINUTES = 120
SKIP_WEEKDAY = 4  # Friday

# ------------------------------ logging -------------------------------------
class ColorFormatter(logging.Formatter):
    RESET = "\033[0m"
    COLORS = {
        logging.DEBUG: "\033[36m",   # cyan
        logging.INFO: "\033[92m",    # green
        logging.WARNING: "\033[93m",# yellow
        logging.ERROR: "\033[91m",  # red
        logging.CRITICAL: "\033[95m",# magenta
    }

    def format(self, record: logging.LogRecord) -> str:
        color = self.COLORS.get(record.levelno, self.RESET)
        level = record.levelname.upper().ljust(8)
        trusted_stamp = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
        stamp = trusted_stamp.strftime("%H:%M:%S") if trusted_stamp else "--:--:--"
        category = getattr(record, "category", "SYS").upper().ljust(7)
        message = super().format(record)
        return f"{color}[{level}]\033[0m {stamp} │ \033[96m[{category}]\033[0m {message}"

handler = logging.StreamHandler()
handler.setFormatter(ColorFormatter("%(message)s"))
logger = logging.getLogger("pysmarthome")
logger.setLevel(os.getenv("PYSMART_LOG_LEVEL", "INFO").upper())
logger.handlers.clear()
logger.propagate = False


class QuietRuntimeLogFilter(logging.Filter):
    """Keep the live console focused while preserving errors and useful readings."""
    _SUPPRESSED_SYNC_PREFIXES = (
        "GitHub sync cycle started", "Preparing repository transaction",
        "Fast sync scope locked", "GitHub shallow inventory loaded",
        "Active-day publication plan ready",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        category = str(getattr(record, "category", "SYS")).upper()
        message = record.getMessage()
        if record.levelno >= logging.WARNING:
            return True
        if category == "SYNC" and message.startswith(self._SUPPRESSED_SYNC_PREFIXES):
            return False
        if category == "AUDIT" and message.startswith((
            "Starting scheduled 7-day", "Weekly full-history reconciliation starting",
            "Full-history inventory", "Reconciliation progress",
        )):
            return False
        return True


quiet_runtime_filter = QuietRuntimeLogFilter()
handler.addFilter(quiet_runtime_filter)
logger.addHandler(handler)


class LogBufferHandler(logging.Handler):
    """Keep a bounded, structured copy of recent server logs for the UI."""

    def __init__(self, capacity: int = 2400) -> None:
        super().__init__(level=logging.INFO)
        self.capacity = max(100, int(capacity))
        self.rows: deque[dict[str, Any]] = deque(maxlen=self.capacity)
        self.buffer_lock = threading.RLock()
        self.sequence = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            trusted_stamp = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
            row = {
                "id": 0,
                "timestamp": trusted_stamp.replace(microsecond=0).isoformat() if trusted_stamp else None,
                "timestamp_trusted": bool(trusted_stamp),
                "level": record.levelname.upper(),
                "category": str(getattr(record, "category", "SYS")).upper(),
                "message": record.getMessage()[:1200],
            }
            with self.buffer_lock:
                self.sequence += 1
                row["id"] = self.sequence
                self.rows.append(row)
        except Exception:
            self.handleError(record)

    def snapshot(self, after_id: int = 0, limit: int = 250) -> dict[str, Any]:
        limit = max(1, min(1000, int(limit)))
        with self.buffer_lock:
            rows = [dict(item) for item in self.rows if int(item["id"]) > after_id]
            return {
                "logs": rows[-limit:],
                "latest_id": self.sequence,
                "buffered": len(self.rows),
                "capacity": self.capacity,
            }


log_buffer = LogBufferHandler()
log_buffer.addFilter(quiet_runtime_filter)
logger.addHandler(log_buffer)

# ----------------------------- state ----------------------------------------
state_lock = threading.RLock()
data_lock = threading.RLock()
github_lock = threading.Lock()
# One exclusive lock serializes sensor-data maintenance and GitHub commits.
sync_lock = threading.Lock()
worker_started = False
sync_worker_started = False
integrity_audit_worker_started = False
market_worker_started = False
clock_worker_started = False
startup_repair_done = False
startup_repair_lock = threading.Lock()
worker_stop_event = threading.Event()
market_lock = threading.RLock()
market_snapshot: dict[str, Any] | None = None
market_snapshot_fetched_at = 0.0
market_snapshot_error = "not fetched yet"
market_snapshot_source = "none"
market_last_attempt_at = 0.0
market_consecutive_failures = 0
market_last_result_state = "unknown"  # fresh | stale | error | unknown
market_source_checks: list[dict[str, Any]] = []
market_device_health: dict[str, dict[str, Any]] = {
    board: {
        "name": cfg["name"], "requests": 0, "successes": 0, "failures": 0,
        "stale_responses": 0, "last_request_at": None, "last_served_at": None,
        "last_fresh_at": None, "last_state": "unknown", "last_error": None,
        "last_usd_toman": None, "last_gold18k_toman": None,
    }
    for board, cfg in BOARDS.items()
}

sensors: dict[str, dict[str, Any]] = {
    key: {
        "temperature": None,
        "humidity": None,
        "last_seen_monotonic": 0.0,
        "last_success": None,
        "last_sample_archived": False,
        "last_archive_error": None,
        "last_error": None,
        "latency_ms": None,
        "samples": 0,
        "consecutive_failures": 0,
    }
    for key in BOARDS
}

runtime: dict[str, Any] = {
    "started_at_monotonic": time.monotonic(),
    "last_poll": None,
    "last_publish": None,
    "last_publish_ok": None,
    "publish_error": None,
    "last_sync_attempt_at": None,
    "last_sync_success_at": None,
    "last_sync_error": None,
    "poll_cycles": 0,
    "sync_in_progress": False,
    "sync_started_at": None,
    "last_sync_duration_seconds": None,
    "last_full_audit_at": None,
    "next_full_audit_at": None,
    "last_repo_audit": None,
    "last_data_repair": None,
    "market_sensor_requests": 0,
    "market_sensor_successes": 0,
    "market_sensor_failures": 0,
    "market_sensor_stale_responses": 0,
    "market_sensor_last_request_at": None,
    "market_sensor_last_success_at": None,
    "market_sensor_last_client": None,
}

# ----------------------------- time/helpers ---------------------------------
def trusted_utc_now() -> dt.datetime | None:
    """Return trusted UTC only while the HTTPS quorum anchor is within holdover."""
    return TRUSTED_CLOCK.now_utc() if TRUSTED_CLOCK.is_trusted() else None


def iran_now() -> dt.datetime:
    """Current Tehran time for visual-only fallbacks; never use for persisted telemetry."""
    trusted = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
    return (trusted or dt.datetime.now(IRAN_TZ)).replace(microsecond=0)


def iso_now() -> str | None:
    """Trusted timestamp for records and APIs; None means time is not verified."""
    trusted = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
    return trusted.replace(microsecond=0).isoformat() if trusted else None


def today() -> dt.date:
    """Calendar date for the UI; timestamped writes separately require trusted time."""
    return iran_now().date()


def iso_from_monotonic(started_at: float) -> str | None:
    """Translate a monotonic event age back into a trusted calendar timestamp."""
    now_iran = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
    if now_iran is None:
        return None
    elapsed = max(0.0, time.monotonic() - float(started_at))
    return (now_iran - dt.timedelta(seconds=elapsed)).replace(microsecond=0).isoformat()


def valid_date(value: Any) -> bool:
    try:
        dt.date.fromisoformat(str(value))
        return True
    except (TypeError, ValueError):
        return False


def valid_hhmm(value: Any) -> bool:
    try:
        dt.datetime.strptime(str(value), "%H:%M")
        return True
    except (TypeError, ValueError):
        return False


def minutes_of(value: str) -> int:
    h, m = map(int, value.split(":"))
    return h * 60 + m


def hhmm(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    return f"{h:02d}:{m:02d}"


def iso_for_date_time(date_value: dt.date, time_value: str) -> dt.datetime:
    h, m = map(int, time_value.split(":"))
    return dt.datetime.combine(date_value, dt.time(h, m), tzinfo=IRAN_TZ)


def date_range_for(name: str, end_date: dt.date) -> list[dt.date]:
    if name == "daily":
        offsets = [0]
    elif name == "yesterday":
        offsets = [1]
    elif name == "weekly":
        offsets = list(range(6, -1, -1))
    elif name == "monthly":
        offsets = list(range(29, -1, -1))
    else:
        raise ValueError("invalid range")
    return [end_date - dt.timedelta(days=o) for o in offsets]

# --------------------------- outage engine ----------------------------------
def default_schedule() -> dict[str, dict[str, str]]:
    """Seed the cycle around today: today = 13:00-15:00, Fridays = none."""
    ref = today()
    return generate_schedule(ref, 13, span=14)


def load_outage() -> dict[str, dict[str, str]]:
    try:
        raw = json.loads(OUTAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, dict[str, str]] = {}
    for key, item in raw.items():
        if not valid_date(key) or not isinstance(item, dict):
            continue
        start = item.get("start")
        end = item.get("end")
        if not (valid_hhmm(start) and valid_hhmm(end)):
            continue
        if minutes_of(start) < 540 or minutes_of(end) > 1260 or minutes_of(end) - minutes_of(start) != OUTAGE_DURATION_MINUTES:
            continue
        clean[str(key)] = {"start": start, "end": end}
    return clean


def save_outage(schedule: dict[str, dict[str, str]]) -> None:
    tmp = OUTAGE_FILE.with_suffix(".tmp")
    raw = json.dumps(schedule, ensure_ascii=False, indent=2, sort_keys=True)
    with data_lock:
        tmp.write_text(raw, encoding="utf-8")
        tmp.replace(OUTAGE_FILE)


def generate_schedule(reference_date: dt.date, reference_start_hour: int, span: int = 21) -> dict[str, dict[str, str]]:
    """Generate both past and future slots from one reference slot.

    The cycle advances one slot per non-Friday day. Friday has no outage and
    does not consume a slot. After 19:00-21:00 the next non-Friday slot wraps
    to 09:00-11:00.
    """
    if reference_start_hour not in SLOTS:
        raise ValueError("reference start must be one of 09,11,13,15,17,19")
    ref_index = SLOTS.index(reference_start_hour)
    result: dict[str, dict[str, str]] = {}
    for offset in range(-span, span + 1):
        day = reference_date + dt.timedelta(days=offset)
        if day.weekday() == SKIP_WEEKDAY:
            continue
        # Count non-Friday days between reference and target, excluding reference itself.
        step = 1 if offset >= 0 else -1
        shift = 0
        cursor = reference_date
        for _ in range(abs(offset)):
            cursor += dt.timedelta(days=step)
            if cursor.weekday() != SKIP_WEEKDAY:
                shift += step
        slot = SLOTS[(ref_index + shift) % len(SLOTS)]
        result[day.isoformat()] = {"start": f"{slot:02d}:00", "end": f"{slot + 2:02d}:00"}
    return result


def ensure_outage_schedule() -> None:
    global outage_schedule
    if not TRUSTED_CLOCK.is_trusted():
        return
    with state_lock:
        if not outage_schedule:
            outage_schedule = default_schedule()
            save_outage(outage_schedule)
            logger.info("Outage cycle initialized: today 13:00–15:00", extra={"category": "OUTAGE"})
        else:
            # Always keep a usable window around now. Prefer the latest stored
            # reference for existing data, then generate any missing dates.
            today_key = today().isoformat()
            if today_key not in outage_schedule and today().weekday() != SKIP_WEEKDAY:
                # Derive today's slot from nearest stored non-Friday date.
                nearest = min(
                    (k for k in outage_schedule if valid_date(k)),
                    key=lambda k: abs((dt.date.fromisoformat(k) - today()).days),
                    default=None,
                )
                if nearest:
                    ref_day = dt.date.fromisoformat(nearest)
                    ref_start = int(outage_schedule[nearest]["start"][:2])
                    regenerated = generate_schedule(ref_day, ref_start, span=21)
                    outage_schedule.update(regenerated)
                    save_outage(outage_schedule)
                else:
                    outage_schedule = default_schedule()
                    save_outage(outage_schedule)


outage_schedule = load_outage()
ensure_outage_schedule()


def update_outage_from_reference(date_value: str, start: str, end: str) -> dict[str, dict[str, str]]:
    if not TRUSTED_CLOCK.is_trusted():
        raise ValueError("trusted server time is unavailable; outage schedule was not changed")
    if not valid_date(date_value) or not valid_hhmm(start) or not valid_hhmm(end):
        raise ValueError("invalid date or time")
    if minutes_of(start) < 540 or minutes_of(end) > 1260:
        raise ValueError("outage must be within 09:00-21:00")
    if minutes_of(end) - minutes_of(start) != OUTAGE_DURATION_MINUTES:
        raise ValueError("outage duration must be exactly 2 hours")
    start_hour = int(start[:2])
    if start_hour not in SLOTS or start != f"{start_hour:02d}:00":
        raise ValueError("start must align to a 2-hour cycle slot")
    reference_date = dt.date.fromisoformat(date_value)
    if reference_date.weekday() == SKIP_WEEKDAY:
        raise ValueError("Friday is reserved as the no-outage day; choose another reference date")
    generated = generate_schedule(reference_date, start_hour, span=45)
    with state_lock:
        outage_schedule.clear()
        outage_schedule.update(generated)
        save_outage(outage_schedule)
    logger.info("Cycle recalculated from %s %s–%s", date_value, start, end, extra={"category": "OUTAGE"})
    return dict(outage_schedule)

# --------------------------- CSV storage ------------------------------------
def csv_path(board: str, date_value: str) -> Path:
    if board not in BOARDS or not valid_date(date_value):
        raise ValueError("invalid board/date")
    path = (DATA_DIR / f"{board}_{date_value}.csv").resolve()
    if DATA_DIR.resolve() not in path.parents:
        raise ValueError("invalid data path")
    return path


def append_sample(board: str, temperature: float, humidity: float, timestamp: dt.datetime) -> None:
    path = csv_path(board, timestamp.date().isoformat())
    path.parent.mkdir(parents=True, exist_ok=True)
    with data_lock:
        new_file = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if new_file:
                writer.writerow(["time", "temperature", "humidity"])
            writer.writerow([
                timestamp.strftime("%H:%M:%S"),
                f"{temperature:.2f}",
                f"{humidity:.2f}",
            ])
            fh.flush()
            os.fsync(fh.fileno())


def read_samples(board: str, date_value: str) -> list[dict[str, Any]]:
    path = csv_path(board, date_value)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with data_lock:
            with path.open("r", newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    try:
                        temperature = float(row["temperature"])
                        humidity = float(row["humidity"])
                        time_value = str(row["time"])
                        rows.append({
                            "date": date_value,
                            "time": time_value,
                            "temperature": temperature,
                            "humidity": humidity,
                        })
                    except (KeyError, TypeError, ValueError):
                        continue
    except OSError as exc:
        logger.warning("Could not read %s: %s", path, exc, extra={"category": "DATA"})
    return rows

# ---------------------------- sensor polling --------------------------------
# Each sensor owns its own HTTP session; the two pollers can run concurrently
# without sharing mutable requests.Session state with each other or GitHub sync.
sensor_sessions = {board: requests.Session() for board in BOARDS}
for _sensor_session in sensor_sessions.values():
    _sensor_session.headers.update({"User-Agent": "PySmartHome-PC/5.2.1"})
github_session = requests.Session()


def normalize_sensor_payload(
    payload: Any,
    expected_node: str | None = None,
    max_sensor_age_ms: int = 30_000,
) -> tuple[float, float]:
    if not isinstance(payload, dict):
        raise ValueError("sensor payload is not an object")
    if expected_node is not None:
        received_node = str(payload.get("node", "")).strip()
        if received_node != expected_node:
            raise ValueError(f"wrong sensor node identity: expected {expected_node}, received {received_node or 'missing'}")
    if payload.get("sensor_age_ms") is not None:
        try:
            sensor_age_ms = float(payload["sensor_age_ms"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid sensor_age_ms") from exc
        if not math.isfinite(sensor_age_ms) or sensor_age_ms < 0 or sensor_age_ms > max_sensor_age_ms:
            raise ValueError(f"sensor sample is stale or has an invalid age ({sensor_age_ms:g} ms)")
    temperature = payload.get("temperature", payload.get("temp"))
    humidity = payload.get("humidity", payload.get("hum"))
    temperature = float(temperature)
    humidity = float(humidity)
    if not math.isfinite(temperature) or not -40 <= temperature <= 100:
        raise ValueError("invalid temperature")
    if not math.isfinite(humidity) or not 0 <= humidity <= 100:
        raise ValueError("invalid humidity")
    return round(temperature, 2), round(humidity, 2)


def poll_board(board: str) -> None:
    started = time.perf_counter()
    url = BOARDS[board]["url"]
    try:
        response = sensor_sessions[board].get(url, timeout=HTTP_TIMEOUT)
        latency = int((time.perf_counter() - started) * 1000)
        response.raise_for_status()
        payload = response.json()
        temperature, humidity = normalize_sensor_payload(payload, expected_node=BOARDS[board]["node_id"])
        trusted_stamp = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
        archived = False
        archive_error = None
        if trusted_stamp is not None:
            try:
                append_sample(board, temperature, humidity, trusted_stamp.replace(microsecond=0))
                archived = True
            except OSError as exc:
                # Disk/storage faults must not make a healthy ESP32 appear offline.
                archive_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                logger.error("Live sensor value received but CSV archival failed • %s • %s", BOARDS[board]["name"], archive_error, extra={"category": "DATA"})
        else:
            archive_error = "Trusted network time is unavailable; timestamped archival is paused"
            logger.warning("Live value received but not archived • trusted network time is unavailable", extra={"category": "CLOCK"})
        with state_lock:
            s = sensors[board]
            s.update({
                "temperature": temperature,
                "humidity": humidity,
                "last_seen_monotonic": time.monotonic(),
                "last_success": trusted_stamp.replace(microsecond=0).isoformat() if trusted_stamp else None,
                "last_sample_archived": archived,
                "last_archive_error": archive_error,
                "last_error": None,
                "latency_ms": latency,
                "samples": int(s["samples"]) + 1,
                "consecutive_failures": 0,
            })
        logger.info("%s → %.2f°C / %.1f%% • %d ms", BOARDS[board]["name"], temperature, humidity, latency, extra={"category": "POLL"})
    except Exception as exc:
        with state_lock:
            sensors[board]["last_error"] = str(exc)
            sensors[board]["consecutive_failures"] += 1
        logger.warning("Sensor offline • %s • waiting for next retry", BOARDS[board]["name"], extra={"category": "POLL"})


def poll_all() -> None:
    # Do not let a slow/offline node delay fresh readings from the other room.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(BOARDS), thread_name_prefix="sensor-poll") as pool:
        list(pool.map(poll_board, BOARDS))
    with state_lock:
        runtime["last_poll"] = iso_now()
        runtime["poll_cycles"] += 1

# ----------------------------- github sync ----------------------------------
def github_enabled() -> bool:
    return bool(GITHUB_TOKEN)


def _atomic_write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with data_lock:
        with temporary.open("wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)


def load_repo_audit_state() -> dict[str, Any] | None:
    try:
        payload = json.loads(REPO_AUDIT_STATE_FILE.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_repo_audit_state(payload: dict[str, Any]) -> None:
    try:
        _atomic_write(REPO_AUDIT_STATE_FILE, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except OSError as exc:
        logger.warning("Repository audit status could not be persisted: %s", exc, extra={"category": "AUDIT"})


def github_sync_engine() -> GitHubSyncEngine:
    return GitHubSyncEngine(
        data_dir=DATA_DIR,
        owner=GITHUB_USER,
        repo=GITHUB_REPO,
        branch=GITHUB_BRANCH,
        token=GITHUB_TOKEN,
        timeout=HTTP_TIMEOUT + 5,
        session=github_session,
        logger=logger,
        io_lock=data_lock,
        clock_now=trusted_utc_now,
    )


def github_sync_status() -> dict[str, Any]:
    status = github_sync_engine().status()
    status.update({
        "enabled": github_enabled(),
        "repository": f"{GITHUB_USER}/{GITHUB_REPO}",
        "branch": GITHUB_BRANCH,
        "strategy": "two-way-merge + SHA-256 manifest + atomic Git commit",
        "interval_seconds": PUBLISH_INTERVAL,
        "credentials_configured": github_enabled(),
        "credential_source": GITHUB_TOKEN_SOURCE,
    })
    return status


def ensure_startup_data_repair() -> dict[str, Any] | None:
    """Run one immediate, trusted-time repair pass per process start.

    This is independent of the seven-day cadence. A failed repair is retried
    on the next sync cycle; a successful pass is idempotently skipped.
    """
    global startup_repair_done
    if startup_repair_done or not TRUSTED_CLOCK.is_trusted():
        return runtime.get("last_data_repair")
    with startup_repair_lock:
        if startup_repair_done or not TRUSTED_CLOCK.is_trusted():
            return runtime.get("last_data_repair")
        try:
            report = github_sync_engine().repair_local_store()
            with state_lock:
                runtime["last_data_repair"] = report
            logger.info(
                "Immediate data recovery pass completed • scanned=%s repaired=%s quarantined=%s future-files=%s future-rows=%s",
                report.get("scanned", 0), report.get("repaired", 0), report.get("quarantined", 0),
                report.get("future_files", 0), report.get("future_rows", 0), extra={"category": "AUDIT"},
            )
            startup_repair_done = bool(report.get("ok"))
            return report
        except Exception as exc:
            logger.error("Immediate data recovery pass failed; it will retry on the next sync • %s", str(exc)[:220], extra={"category": "AUDIT"})
            with state_lock:
                runtime["last_data_repair"] = {"ok": False, "error": str(exc)[:240], "checked_at": iso_now()}
            return runtime["last_data_repair"]


def build_status_snapshot() -> dict[str, Any]:
    """Build the public snapshot from current in-memory telemetry and sync state.

    generated_at is deliberately a snapshot-build timestamp. A copy found on
    GitHub Pages proves that this snapshot was committed, but its age is still
    checked by the browser; it is never treated as proof of live sensor health.
    """
    if not TRUSTED_CLOCK.is_trusted() or not iso_now():
        raise RuntimeError("Trusted server time is unavailable; refusing to publish a timestamped snapshot")
    sync_state = github_sync_status()
    generated_at = iso_now()
    repair_full = runtime.get("last_data_repair") or {}
    repair_public = {
        "ok": repair_full.get("ok"),
        "scanned": int(repair_full.get("scanned", 0) or 0),
        "repaired": int(repair_full.get("repaired", 0) or 0),
        "quarantined": int(repair_full.get("quarantined", 0) or 0),
        "future_files": int(repair_full.get("future_files", 0) or 0),
        "future_rows": int(repair_full.get("future_rows", 0) or 0),
        "conflicting_files": int(repair_full.get("conflicting_files", 0) or 0),
        "conflicting_timestamps": int(repair_full.get("conflicting_timestamps", 0) or 0),
        "conflicting_rows": int(repair_full.get("conflicting_rows", 0) or 0),
        "unrecoverable_count": len(repair_full.get("unrecoverable") or []),
        "duration_seconds": repair_full.get("duration_seconds"),
        "error": str(repair_full.get("error") or "")[:180] or None,
    }
    active_day = today().isoformat()
    active_day_files: dict[str, dict[str, Any]] = {}
    for board in BOARDS:
        name = f"{board}_{active_day}.csv"
        path = DATA_DIR / name
        try:
            with data_lock:
                raw = path.read_bytes() if path.is_file() else b""
            if raw:
                try:
                    row_count = len(parse_sensor_csv(raw))
                    valid_csv = True
                except ValueError:
                    row_count = 0
                    valid_csv = False
                    logger.warning("Current-day sensor file is invalid and will not be reported as fresh • %s", name, extra={"category": "DATA"})
                active_day_files[name] = {
                    "size_bytes": len(raw),
                    "rows": row_count,
                    "valid": valid_csv,
                    "sha256": __import__("hashlib").sha256(raw).hexdigest(),
                }
        except OSError:
            continue

    with state_lock:
        now_mono = time.monotonic()
        nodes = {
            board: {
                "name": cfg["name"],
                "node_id": cfg["node_id"],
                "online": (sensors[board]["last_seen_monotonic"] > 0 and (now_mono - float(sensors[board]["last_seen_monotonic"])) <= NODE_TIMEOUT),
                "temperature": sensors[board]["temperature"],
                "humidity": sensors[board]["humidity"],
                "last_seen": sensors[board]["last_success"],
                "last_sample_archived": sensors[board].get("last_sample_archived", False),
                "latency_ms": sensors[board]["latency_ms"],
                "samples": sensors[board]["samples"],
                "consecutive_failures": sensors[board]["consecutive_failures"],
            }
            for board, cfg in BOARDS.items()
        }
        return {
            "schema_version": 6,
            "generated_at": generated_at,
            "timezone": "Asia/Tehran",
            "clock": TRUSTED_CLOCK.status(),
            "nodes": nodes,
            "server": {
                "uptime_seconds": max(0, int(now_mono - runtime["started_at_monotonic"])),
                "last_poll": runtime["last_poll"],
                # last_publish remains for backwards compatibility. New clients
                # use snapshot age and last_successful_sync_at as separate facts.
                "last_publish": runtime["last_publish"],
                "publish_ok": runtime["last_publish_ok"],
                "last_sync_attempt_at": runtime.get("last_sync_attempt_at"),
                "last_successful_sync_at": sync_state.get("last_success_at"),
                "last_sync_error": runtime.get("last_sync_error") or sync_state.get("last_error"),
                "last_data_sync_complete": sync_state.get("last_data_sync_complete", True),
                "missing_required_files": list(sync_state.get("missing_required_files") or []),
                "last_snapshot_published_at": sync_state.get("last_snapshot_published_at"),
                "last_data_repair": repair_public,
                "last_sync_duration_seconds": runtime.get("last_sync_duration_seconds"),
                "last_sync_result": dict(runtime.get("last_sync_result") or {}),
                "last_full_audit_at": runtime.get("last_full_audit_at"),
                "sync_in_progress": runtime.get("sync_in_progress", False),
                "poll_interval_seconds": POLL_INTERVAL,
                "publish_interval_seconds": PUBLISH_INTERVAL,
                "active_day": active_day,
                "active_day_files": active_day_files,
                "snapshot_created_at": generated_at,
            },
            "thresholds": {"temperature_alert_c": TEMP_ALERT_THRESHOLD},
        }


def publish_to_github_once(deep_audit: bool = False, *, lock_already_acquired: bool = False) -> bool:
    """Reconcile local/GitHub data without ever pausing sensor collection.

    The current Iran-day CSVs are explicitly supplied as required publication
    targets. The sync engine confirms that each exists in the remote commit (or
    already has the exact remote blob SHA) before the cycle is reported healthy.
    """
    sync_started = time.monotonic()
    attempt_at = iso_now()
    if not TRUSTED_CLOCK.is_trusted() or not attempt_at:
        with state_lock:
            runtime["last_publish_ok"] = False
            runtime["publish_error"] = "Trusted network time is unavailable; timestamped publishing is paused"
            runtime["last_sync_error"] = runtime["publish_error"]
            runtime["last_sync_duration_seconds"] = round(time.monotonic() - sync_started, 2)
        logger.error("GitHub publication paused • trusted HTTPS time quorum is unavailable", extra={"category": "CLOCK"})
        return False
    with state_lock:
        runtime["last_sync_attempt_at"] = attempt_at

    if not github_enabled():
        with state_lock:
            runtime["last_publish"] = attempt_at
            runtime["last_publish_ok"] = False
            runtime["publish_error"] = "GitHub token is not configured"
            runtime["last_sync_error"] = runtime["publish_error"]
            runtime["last_sync_duration_seconds"] = round(time.monotonic() - sync_started, 2)
        logger.error("GitHub sync attempt skipped • token is not configured • local sensor data remains safe", extra={"category": "SYNC"})
        return False

    # Acquire ownership before marking the worker active. A manual click/API
    # request must never clear the status of a sync already running in the
    # background worker.
    if not lock_already_acquired and not sync_lock.acquire(blocking=False):
        logger.warning("GitHub sync cycle skipped • another reconciliation still owns the sync lock", extra={"category": "SYNC"})
        return False

    with state_lock:
        runtime["sync_in_progress"] = True
        runtime["sync_started_at"] = attempt_at

    try:
        ensure_startup_data_repair()
        active_day = today().isoformat()
        required_files: list[str] = []
        active_summary: list[str] = []
        for board in BOARDS:
            path = csv_path(board, active_day)
            # Always include both current-day filenames. If a local file is missing,
            # the fast sync can restore its verified GitHub copy instead of silently
            # omitting it from the sync scope.
            required_files.append(path.name)
            try:
                with data_lock:
                    raw = path.read_bytes() if path.is_file() else b""
                if raw:
                    try:
                        active_rows = len(parse_sensor_csv(raw))
                        active_summary.append(f"{path.name}:{active_rows} rows")
                    except ValueError:
                        active_summary.append(f"{path.name}:INVALID")
                        logger.warning("GitHub sync will quarantine/recover the current-day sensor file", extra={"category": "SYNC"})
                else:
                    active_summary.append(f"{path.name}:MISSING (remote recovery enabled)")
            except OSError:
                active_summary.append(f"{path.name}:UNREADABLE (remote recovery enabled)")
                logger.warning("GitHub sync will attempt recovery of unreadable current-day file • %s", path.name, extra={"category": "SYNC"})

        logger.debug(
            "GitHub sync cycle started • interval=%ss • Iran day=%s • current-day files=%s",
            PUBLISH_INTERVAL, active_day, ", ".join(active_summary) if active_summary else "none yet",
            extra={"category": "SYNC"},
        )

        if deep_audit:
            logger.info("Starting scheduled 7-day integrity audit and GitHub reconciliation", extra={"category": "AUDIT"})
        snapshot = build_status_snapshot()
        # If this marker reaches GitHub Pages, the surrounding repository
        # transaction succeeded. It is intentionally separate from the
        # previous completed-sync timestamp stored in sync-state.json.
        snapshot["server"]["publish_attempt_at"] = attempt_at
        snapshot["server"]["publish_interval_seconds"] = PUBLISH_INTERVAL
        snapshot["server"]["poll_interval_seconds"] = POLL_INTERVAL
        try:
            _atomic_write(STATUS_FILE, json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n")
        except OSError as exc:
            logger.error("Could not write local status snapshot: %s", exc, extra={"category": "SYNC"})
            raise

        logger.debug(
            "Preparing repository transaction • managed files include %s current-day sensor file(s)",
            len(required_files), extra={"category": "SYNC"},
        )
        result = github_sync_engine().sync_once(deep_audit=deep_audit, required_files=required_files)
        ok = bool(result.get("ok"))
        # A missing local daily CSV may have been restored from GitHub during
        # this transaction. Rebuild status.json after that recovery and publish
        # it in a second shallow transaction, so Pages sees the recovered file
        # immediately rather than waiting for the next five-minute cycle.
        if ok and (int(result.get("downloaded", 0) or 0) > 0 or int(result.get("recovered", 0) or 0) > 0):
            try:
                refreshed = build_status_snapshot()
                refreshed["server"]["publish_attempt_at"] = attempt_at
                _atomic_write(STATUS_FILE, json.dumps(refreshed, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n")
                follow_up = github_sync_engine().sync_once(deep_audit=False, required_files=required_files)
                if follow_up.get("ok"):
                    for key in ("uploaded", "downloaded", "merged", "recovered", "baseline_reconciled"):
                        follow_up[key] = int(follow_up.get(key, 0) or 0) + int(result.get(key, 0) or 0)
                    follow_up["first_recovery_commit_sha"] = result.get("commit_sha")
                    result = follow_up
                    logger.info("Published a refreshed dashboard snapshot after restoring local history", extra={"category": "SYNC"})
                else:
                    follow_error = str(follow_up.get("error") or "unknown error")[:180]
                    result["post_recovery_status_sync_error"] = follow_error
                    result["error"] = "History was restored locally; publishing the refreshed dashboard snapshot will retry: " + follow_error
                    logger.warning("History was restored locally, but the refreshed status snapshot needs another sync attempt • %s", follow_error, extra={"category": "SYNC"})
            except Exception as refresh_exc:
                follow_error = str(refresh_exc)[:180]
                result["post_recovery_status_sync_error"] = follow_error
                result["error"] = "History was restored locally; publishing the refreshed dashboard snapshot will retry: " + follow_error
                logger.warning("Could not republish dashboard status after history recovery • %s", follow_error, extra={"category": "SYNC"})
        state_payload = result.get("state") if isinstance(result.get("state"), dict) else {}
        completed_at = iso_now()
        actual_success_at = state_payload.get("last_success_at") if ok and not result.get("partial") else None
        with state_lock:
            runtime["last_publish"] = completed_at
            runtime["last_publish_ok"] = ok and bool(result.get("snapshot_published", ok))
            runtime["publish_error"] = result.get("error")
            runtime["last_sync_error"] = result.get("error")
            if ok:
                runtime["last_sync_success_at"] = actual_success_at or completed_at
            runtime["last_sync_result"] = {
                "uploaded": int(result.get("uploaded", 0) or 0),
                "downloaded": int(result.get("downloaded", 0) or 0),
                "merged": int(result.get("merged", 0) or 0),
                "recovered": int(result.get("recovered", 0) or 0),
                "commit_sha": str(result.get("commit_sha") or ""),
                "completed_at": completed_at,
                "baseline_reconciled": int(result.get("baseline_reconciled", 0) or 0),
                "full_audit": bool(deep_audit),
                "verified_required_files": list(result.get("verified_required_files") or []),
                "published_paths": list(result.get("published_paths") or []),
                "partial": bool(result.get("partial")),
                "snapshot_published": bool(result.get("snapshot_published", ok)),
                "missing_required_files": list(result.get("missing_required_files") or []),
                "post_recovery_status_sync_error": result.get("post_recovery_status_sync_error"),
            }
            if deep_audit:
                runtime["last_full_audit_at"] = result.get("last_full_audit_at") or runtime.get("last_full_audit_at")
        if ok and result.get("partial"):
            logger.warning(
                "GitHub dashboard snapshot published; data recovery remains pending • missing=%s",
                ", ".join(result.get("missing_required_files") or []), extra={"category": "SYNC"},
            )
        elif ok:
            logger.info(
                "GitHub sync successful • %s daily sensor file(s) • %.1fs%s",
                len(result.get("verified_required_files") or []), time.monotonic() - sync_started,
                " • full history reconciliation passed" if deep_audit else "",
                extra={"category": "AUDIT" if deep_audit else "SYNC"},
            )
        else:
            logger.error("GitHub sync failed • %s", str(result.get("error", "unknown error")).splitlines()[0][:220], extra={"category": "AUDIT" if deep_audit else "SYNC"})
        return ok
    except Exception as exc:
        with state_lock:
            runtime["last_publish"] = iso_now()
            runtime["last_publish_ok"] = False
            runtime["publish_error"] = str(exc)
            runtime["last_sync_error"] = str(exc)
        logger.error("GitHub sync failed • %s", str(exc).splitlines()[0][:220], extra={"category": "SYNC"})
        return False
    finally:
        with state_lock:
            runtime["sync_in_progress"] = False
            runtime["last_sync_duration_seconds"] = round(time.monotonic() - sync_started, 2)
        if not lock_already_acquired:
            sync_lock.release()

# ----------------------------- market cache ---------------------------------
def validate_market_snapshot(payload: Any) -> dict[str, Any]:
    """Validate the small, versioned payload produced by the GitHub Action."""
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise ValueError("unsupported market snapshot schema")

    normalized: dict[str, Any] = {"v": 1}
    for key in ("usd_toman", "gold18k_toman"):
        value = payload.get(key)
        if isinstance(value, bool):
            raise ValueError(f"invalid {key}")
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"invalid {key}") from exc
        if number <= 0 or number > 10**15:
            raise ValueError(f"out-of-range {key}")
        normalized[key] = number

    updated_at = payload.get("updated_at")
    if not isinstance(updated_at, str) or len(updated_at) < 10 or len(updated_at) > 32:
        raise ValueError("invalid updated_at")
    try:
        dt.datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid updated_at") from exc
    normalized["updated_at"] = updated_at
    source_timestamp = payload.get("source_timestamp") or updated_at
    if not isinstance(source_timestamp, str) or len(source_timestamp) < 10 or len(source_timestamp) > 40:
        raise ValueError("invalid source_timestamp")
    try:
        source_dt = _parse_market_datetime(source_timestamp)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("invalid source_timestamp") from exc
    now_utc = trusted_utc_now()
    source_age = int((now_utc - source_dt).total_seconds()) if now_utc else None
    clock_skew = source_age is not None and source_age < -60
    source_stale = source_age is None or source_age > MARKET_MAX_SOURCE_AGE_SECONDS or clock_skew
    normalized["source_timestamp"] = source_timestamp
    normalized["source_age_seconds"] = max(0, source_age) if source_age is not None else None
    normalized["usd_stale"] = bool(payload.get("usd_stale", True)) or source_stale
    normalized["gold_stale"] = bool(payload.get("gold_stale", True)) or source_stale
    return normalized


def _persist_market_cache(payload: dict[str, Any], fetched_at: float) -> None:
    """Atomically persist the last valid snapshot for offline/restart recovery."""
    wrapper = {"saved_at": iso_now(), "snapshot": payload}
    temporary = MARKET_CACHE_FILE.with_suffix(".json.tmp")
    try:
        MARKET_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, MARKET_CACHE_FILE)
    except OSError as exc:
        logger.warning("Market cache could not be saved • using in-memory prices", extra={"category": "MARKET"})
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_market_datetime(value: Any) -> dt.datetime:
    if isinstance(value, bool) or value is None:
        raise ValueError("missing market timestamp")
    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric) or numeric <= 0:
            raise ValueError("invalid market timestamp")
        if numeric > 10_000_000_000:
            numeric /= 1000.0
        return dt.datetime.fromtimestamp(numeric, tz=dt.timezone.utc)
    parsed = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _decode_market_document(raw: bytes, source_url: str) -> dict[str, Any]:
    """Decode either raw JSON or GitHub Contents API's Base64 envelope."""
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON response: {exc}") from exc
    if isinstance(value, dict) and value.get("encoding") == "base64" and isinstance(value.get("content"), str):
        try:
            decoded = base64.b64decode("".join(value["content"].split()), validate=True)
            value = json.loads(decoded.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid GitHub Contents Base64 payload: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("market response root is not a JSON object")
    return value


def _normalize_market_document(value: dict[str, Any]) -> dict[str, Any]:
    """Accept the compact PySmartHome schema or derive it from ArzPulse on the PC."""
    if value.get("v") == 1:
        return validate_market_snapshot(value)

    # Emergency PC-side fallback. The normal path is the tiny precomputed
    # market/esp32.json. If that file cannot be reached, this PC (not the ESP32)
    # can extract the two required fields from ArzPulse's full feed.
    if "dollarPrice" not in value or "gold18K" not in value:
        raise ValueError("unsupported market source: expected compact snapshot or ArzPulse latest.json")
    def to_toman(raw_value: Any, field: str) -> int:
        if isinstance(raw_value, bool) or raw_value is None:
            raise ValueError(f"invalid ArzPulse {field}")
        try:
            amount = Decimal(str(raw_value).strip())
        except (InvalidOperation, ValueError, AttributeError):
            raise ValueError(f"invalid ArzPulse {field}") from None
        if not amount.is_finite() or amount <= 0:
            raise ValueError(f"invalid ArzPulse {field}")
        converted = int((amount / Decimal(10)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if converted <= 0 or converted > 10**15:
            raise ValueError(f"out-of-range ArzPulse {field}")
        return converted

    source_time = _parse_market_datetime(value.get("timestamp"))
    now_utc = trusted_utc_now()
    if now_utc is None:
        raise ValueError("trusted server time is not available; market data cannot be validated yet")
    too_old = now_utc - source_time > dt.timedelta(seconds=MARKET_MAX_AGE_SECONDS) or source_time - now_utc > dt.timedelta(minutes=5)
    stale_flags = value.get("derivedStale") if isinstance(value.get("derivedStale"), dict) else {}
    normalized = {
        "v": 1,
        "updated_at": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source_timestamp": source_time.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "source_age_seconds": max(0, int((now_utc - source_time).total_seconds())),
        "usd_toman": to_toman(value.get("dollarPrice"), "dollarPrice"),
        "gold18k_toman": to_toman(value.get("gold18K"), "gold18K"),
        "usd_stale": bool(stale_flags.get("dollar", True)) or too_old,
        "gold_stale": bool(stale_flags.get("gold18K", True)) or too_old,
    }
    return validate_market_snapshot(normalized)


def _market_source_headers(source_url: str) -> dict[str, str]:
    is_api = "api.github.com/repos/" in source_url and "/contents/" in source_url
    headers = {
        "Accept": "application/vnd.github.raw+json" if is_api else "application/json",
        "Cache-Control": "no-cache",
        "Accept-Encoding": "identity",
        "User-Agent": "PySmartHome-PC/5.2.1 market-proxy",
        "Connection": "close",
    }
    if is_api and GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


def load_market_cache() -> bool:
    """Restore persisted cache, or seed from the repository's bundled market file."""
    global market_snapshot, market_snapshot_fetched_at, market_snapshot_error, market_snapshot_source
    global market_last_result_state
    try:
        wrapper = json.loads(MARKET_CACHE_FILE.read_text(encoding="utf-8"))
        payload = validate_market_snapshot(wrapper.get("snapshot"))
        source_age = _market_source_age(payload)
        fetched_at = time.monotonic()
        with market_lock:
            market_snapshot = payload
            market_snapshot_fetched_at = fetched_at
            age = source_age if source_age is not None else MARKET_MAX_AGE_SECONDS + 1
            market_snapshot_error = "Restored verified cache" if age <= MARKET_MAX_AGE_SECONDS else "Restored cache; age cannot be verified until network time is synchronized"
            market_snapshot_source = "data/market_snapshot_cache.json"
            market_last_result_state = "stale" if (payload.get("usd_stale") or payload.get("gold_stale") or age > MARKET_MAX_AGE_SECONDS) else "fresh"
        logger.info("Restored local market cache • age=%ss", age, extra={"category": "MARKET"})
        return True
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.warning("Saved market cache is invalid • trying repository price files", extra={"category": "MARKET"})

    # Seed from the checked-in market output so first startup can serve prices
    # immediately, even before the first online fetch succeeds.
    candidates = (BASE_DIR / "market" / "esp32.json", ASSET_DIR / "market" / "esp32.json")
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate.resolve())
        if key in seen:
            continue
        seen.add(key)
        try:
            raw = candidate.read_bytes()
            if not raw or len(raw) > 512:
                raise ValueError("bundled ESP32 snapshot is empty or exceeds 512 bytes")
            payload = validate_market_snapshot(_decode_market_document(raw, str(candidate)))
            fetched_at = time.monotonic()
            with market_lock:
                market_snapshot = payload
                market_snapshot_fetched_at = fetched_at
                market_snapshot_error = "Seeded from bundled market/esp32.json; checking online source"
                market_snapshot_source = "market/esp32.json (bundled seed)"
                market_last_result_state = "stale" if payload.get("usd_stale") or payload.get("gold_stale") else "fresh"
            _persist_market_cache(payload, fetched_at)
            logger.info("Seeded market cache from bundled market/esp32.json • bytes=%s", len(raw), extra={"category": "MARKET"})
            return True
        except FileNotFoundError:
            continue
        except Exception as exc:
            logger.warning("Bundled market snapshot could not be loaded • trying online mirrors", extra={"category": "MARKET"})
    return False


def _market_source_label(source_url: str) -> str:
    """Return a safe source label without query strings."""
    host = urlparse(source_url).hostname or "local"
    if "ArzPulse" in source_url:
        return f"ArzPulse · {host}"
    if "PySmartHome-PC" in source_url:
        return f"PySmartHome repository · {host}"
    return host


def _market_source_age(payload: dict[str, Any]) -> int | None:
    try:
        now_utc = trusted_utc_now()
        if now_utc is None:
            return None
        stamp = payload.get("source_timestamp") or payload.get("updated_at")
        age = int((now_utc - _parse_market_datetime(stamp)).total_seconds())
        return max(0, age)
    except (ValueError, TypeError, OverflowError):
        return None


def refresh_market_snapshot_once() -> bool:
    """Fetch prices from mirrors; accept valid stale data as stale, not as a fetch error."""
    global market_snapshot, market_snapshot_fetched_at, market_snapshot_error
    global market_snapshot_source, market_last_attempt_at, market_consecutive_failures
    global market_last_result_state, market_source_checks

    market_last_attempt_at = time.monotonic()
    stale_candidates: list[tuple[int, dict[str, Any], str]] = []
    checks: list[dict[str, Any]] = []
    for source_url in MARKET_SOURCE_URLS:
        checked_at = iso_now()
        label = _market_source_label(source_url)
        try:
            is_api = "api.github.com/repos/" in source_url and "/contents/" in source_url
            params = None if is_api else {"v": int(time.monotonic() * 1000)}
            with requests.get(
                source_url, params=params, headers=_market_source_headers(source_url),
                timeout=(MARKET_CONNECT_TIMEOUT, MARKET_HTTP_TIMEOUT), stream=True,
            ) as response:
                response.raise_for_status()
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > 2 * 1024 * 1024:
                    raise ValueError("market source exceeds the 2 MiB safety limit")
                raw = response.raw.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise ValueError("market source exceeds the 2 MiB safety limit")
            document = _decode_market_document(raw, source_url)
            payload = _normalize_market_document(document)
            age = _market_source_age(payload)
            stale = bool(payload.get("usd_stale") or payload.get("gold_stale") or age is None or age > MARKET_MAX_SOURCE_AGE_SECONDS)
            checks.append({
                "source": label, "state": "stale" if stale else "fresh", "checked_at": checked_at,
                "source_timestamp": payload.get("source_timestamp"), "source_age_seconds": age,
                "detail": "Valid prices received; source timestamp is old" if stale else "Valid and fresh prices received",
            })
            if stale:
                stale_candidates.append((age if age is not None else 10**12, payload, source_url))
                continue

            fetched_at = time.monotonic()
            with market_lock:
                market_snapshot = payload
                market_snapshot_fetched_at = fetched_at
                market_snapshot_error = "OK"
                market_snapshot_source = source_url
                market_consecutive_failures = 0
                market_last_result_state = "fresh"
                market_source_checks = checks + [
                    {"source": _market_source_label(url), "state": "not_checked", "checked_at": None,
                     "source_timestamp": None, "source_age_seconds": None,
                     "detail": "A fresh source was already found"}
                    for url in MARKET_SOURCE_URLS[len(checks):]
                ]
            _persist_market_cache(payload, fetched_at)
            logger.info(
                "Prices updated • USD %s Toman • 18K gold %s Toman/g • source %s",
                f"{payload['usd_toman']:,}", f"{payload['gold18k_toman']:,}", label,
                extra={"category": "MARKET"},
            )
            return True
        except Exception as exc:
            detail = f"{type(exc).__name__}: {str(exc)[:150]}"
            checks.append({
                "source": label, "state": "error", "checked_at": checked_at,
                "source_timestamp": None, "source_age_seconds": None, "detail": detail,
            })

    if stale_candidates:
        # Prefer the source with the newest underlying timestamp, not the first mirror.
        _, payload, source_url = min(stale_candidates, key=lambda item: item[0])
        fetched_at = time.monotonic()
        with market_lock:
            market_snapshot = payload
            market_snapshot_fetched_at = fetched_at
            market_snapshot_error = "Prices received; upstream snapshot is old. Last available values are retained."
            market_snapshot_source = source_url
            market_consecutive_failures = 0
            market_last_result_state = "stale"
            market_source_checks = checks
        _persist_market_cache(payload, fetched_at)
        logger.warning(
            "Prices received but are OLD • USD %s Toman • 18K gold %s Toman/g • source updated %s",
            f"{payload['usd_toman']:,}", f"{payload['gold18k_toman']:,}",
            payload.get("source_timestamp") or payload.get("updated_at"),
            extra={"category": "MARKET"},
        )
        return True

    with market_lock:
        market_snapshot_error = "No valid price source responded"
        market_consecutive_failures += 1
        market_last_result_state = "error"
        market_source_checks = checks
        has_cache = market_snapshot is not None
    logger.warning(
        "Price refresh failed • previous prices %s • source details are available in the health panel",
        "retained" if has_cache else "not available yet", extra={"category": "MARKET"},
    )
    return False



def market_worker_loop() -> None:
    """Refresh market data at a strict five-minute cadence, even after errors.

    Failure backoff is intentionally not shorter than the normal cadence: repeated
    provider failures must never cause a burst of requests or trigger rate limits.
    """
    while not worker_stop_event.is_set():
        started = time.monotonic()
        refresh_market_snapshot_once()
        elapsed = time.monotonic() - started
        worker_stop_event.wait(max(1.0, MARKET_REFRESH_SECONDS - elapsed))


# ---------------------------- background workers ----------------------------
def trusted_clock_worker_loop() -> None:
    """Discipline system time from an HTTPS Date quorum every five minutes."""
    while not worker_stop_event.is_set():
        previous = TRUSTED_CLOCK.status()
        synchronized = TRUSTED_CLOCK.synchronize()
        current = TRUSTED_CLOCK.status()
        if synchronized:
            logger.info(
                "Trusted time synchronized • sources=%s • RTT=%s ms",
                ", ".join(current.get("sources") or []), current.get("round_trip_ms"),
                extra={"category": "CLOCK"},
            )
        elif not previous.get("trusted"):
            logger.warning(
                "Trusted time unavailable • timestamped storage and GitHub publishing remain paused • %s",
                (current.get("error") or "no quorum")[:180], extra={"category": "CLOCK"},
            )
        worker_stop_event.wait(TRUSTED_CLOCK.refresh_seconds)


def sensor_worker_loop() -> None:
    """Poll hardware on a strict ten-second cadence, independent of GitHub."""
    next_tick = time.monotonic()
    while not worker_stop_event.is_set():
        try:
            poll_all()
        except Exception:
            logger.error("Sensor polling worker recovered after an unexpected error", extra={"category": "POLL"})

        next_tick += POLL_INTERVAL
        now = time.monotonic()
        # Never execute a catch-up burst after a slow sensor request.
        if next_tick <= now:
            next_tick = now + POLL_INTERVAL
        worker_stop_event.wait(max(0.1, next_tick - time.monotonic()))


def _utc_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def full_audit_schedule(sync_status: dict[str, Any], now_utc: dt.datetime) -> tuple[bool, float, str]:
    """Return whether the expensive full-history audit is due and its wait time.

    A normal process restart must not invalidate a recent successful audit.
    A one-time baseline is required only when no trustworthy audit marker
    exists, the marker is older than seven days, or recovery is explicitly
    pending. Authentication failures are parked until credentials are fixed.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    now_epoch = now_utc.astimezone(dt.timezone.utc).timestamp()

    if sync_status.get("auth_required"):
        return False, 6 * 60 * 60, "GitHub authentication is blocked; waiting for credential repair"

    marker = _utc_epoch(sync_status.get("last_full_audit_at"))
    if marker is not None and marker > now_epoch + 300:
        return True, 0.0, "last full-audit marker is in the future"

    recovery_reasons = []
    if sync_status.get("state_recovery_required"):
        recovery_reasons.append("saved sync state requires recovery")
    if sync_status.get("last_error_kind") == "recovery_required":
        recovery_reasons.append("recovery baseline is pending")
    if sync_status.get("last_data_sync_complete") is False:
        recovery_reasons.append("current-day data sync is incomplete")
    if sync_status.get("last_full_audit_error"):
        recovery_reasons.append("previous full audit did not complete")

    if recovery_reasons:
        return True, 0.0, "; ".join(recovery_reasons)
    if marker is None:
        return True, 0.0, "no successful full-audit marker exists"

    age = max(0.0, now_epoch - marker)
    remaining = FULL_AUDIT_INTERVAL - age
    if remaining <= 0:
        return True, 0.0, "the seven-day audit interval has elapsed"
    return False, remaining, "a successful full audit is still within its seven-day validity window"


def sync_worker_loop() -> None:
    """Run GitHub reconciliation on a five-minute start-to-start cadence."""
    # Allow the sensor collector to create today's CSV before the first cloud transaction.
    initial_delay = min(20.0, POLL_INTERVAL * 2)
    logger.info("GitHub sync scheduler armed • first attempt in %.0fs", initial_delay, extra={"category": "SYNC"})
    if worker_stop_event.wait(initial_delay):
        return
    while not worker_stop_event.is_set():
        cycle_started = time.monotonic()
        try:
            ok = publish_to_github_once()
        except Exception as exc:
            # A preflight exception must never silently kill this daemon worker.
            logger.error("GitHub sync worker recovered after error • %s", str(exc).splitlines()[0][:220], extra={"category": "SYNC"})
            ok = False

        retry_delay = PUBLISH_INTERVAL
        if not ok and github_enabled():
            sync_state = github_sync_status()
            if sync_state.get("auth_required"):
                retry_delay = 6 * 60 * 60
                logger.error(
                    "GitHub sync paused: credential rejected; update the token and restart • sensor polling remains independent",
                    extra={"category": "SYNC"},
                )
            else:
                logger.debug(
                    "GitHub sync retry scheduled in %ss", retry_delay, extra={"category": "SYNC"},
                )

        elapsed = time.monotonic() - cycle_started
        # Keep a five-minute start-to-start cadence. A slow run is never
        # overlapped; once it releases sync_lock the next eligible run starts.
        wait_seconds = max(0.1, retry_delay - elapsed)
        logger.debug(
            "Sync worker cycle finished in %.2fs; next attempt in %.1fs",
            elapsed, wait_seconds, extra={"category": "SYNC"},
        )
        worker_stop_event.wait(wait_seconds)


def integrity_audit_worker_loop() -> None:
    """Run one complete local/repository integrity pass every trusted 7 days.

    Durable audit times come only from the HTTPS quorum clock. Waiting and retry
    intervals use monotonic time so Windows clock edits cannot move the schedule.
    """
    next_deadline_mono: float | None = None
    last_logged_untrusted = False

    while not worker_stop_event.is_set():
        if not TRUSTED_CLOCK.is_trusted():
            if not last_logged_untrusted:
                logger.warning("Weekly audit is waiting for trusted server time; no local-clock timestamp will be written", extra={"category": "CLOCK"})
                last_logged_untrusted = True
            worker_stop_event.wait(10.0)
            continue

        last_logged_untrusted = False
        now_utc = trusted_utc_now()
        if now_utc is None:
            worker_stop_event.wait(10.0)
            continue

        if next_deadline_mono is None:
            sync_status = github_sync_status()
            audit_due, wait_seconds, due_reason = full_audit_schedule(sync_status, now_utc)
            with state_lock:
                runtime["last_full_audit_at"] = sync_status.get("last_full_audit_at")
                runtime["next_full_audit_at"] = (
                    now_utc.astimezone(IRAN_TZ).isoformat(timespec="seconds")
                    if audit_due
                    else (now_utc + dt.timedelta(seconds=wait_seconds)).astimezone(IRAN_TZ).isoformat(timespec="seconds")
                )
            if audit_due:
                logger.info(
                    "Full-history audit is due • reason=%s • running one verification pass",
                    due_reason, extra={"category": "AUDIT"},
                )
                next_deadline_mono = time.monotonic()
            else:
                logger.info(
                    "Full-history audit not due • last=%s • next in %.1fh • historical files will not be enumerated",
                    sync_status.get("last_full_audit_at") or "unknown",
                    wait_seconds / 3600.0,
                    extra={"category": "AUDIT"},
                )
                next_deadline_mono = time.monotonic() + wait_seconds

        remaining = next_deadline_mono - time.monotonic()
        if remaining > 0:
            worker_stop_event.wait(min(remaining, 60.0))
            continue

        # Reserve one maintenance window for local repair + read-only source
        # audit + full GitHub reconciliation. The five-minute sync worker and
        # manual sync requests will defer rather than race this operation.
        if not sync_lock.acquire(timeout=30.0):
            logger.warning(
                "Integrity audit deferred because a GitHub sync is still active • retry in 30s",
                extra={"category": "AUDIT"},
            )
            next_deadline_mono = time.monotonic() + 30.0
            continue

        started = time.monotonic()
        last_at = None
        try:
            try:
                repair_report = github_sync_engine().repair_local_store()
                with state_lock:
                    runtime["last_data_repair"] = repair_report
                logger.info(
                    "Startup/weekly data repair • scanned=%s repaired=%s quarantined=%s future-files=%s future-rows=%s",
                    repair_report.get("scanned", 0), repair_report.get("repaired", 0), repair_report.get("quarantined", 0),
                    repair_report.get("future_files", 0), repair_report.get("future_rows", 0), extra={"category": "AUDIT"},
                )
                repo_result = audit_repository_files(
                    BASE_DIR, GITHUB_USER, GITHUB_REPO, GITHUB_BRANCH,
                    token=GITHUB_TOKEN, session=github_session,
                    timeout=HTTP_TIMEOUT + 8, now_utc=now_utc,
                )
                with state_lock:
                    runtime["last_repo_audit"] = repo_result
                save_repo_audit_state(repo_result)
                if repo_result.get("ok"):
                    logger.info(
                        "Weekly project source audit passed • files=%s • local/repository tree matches",
                        repo_result.get("matching_files", 0), extra={"category": "AUDIT"},
                    )
                else:
                    logger.warning(
                        "Weekly project source audit found drift • mismatch=%s • missing local=%s • local-only=%s",
                        repo_result.get("mismatched_count", 0), repo_result.get("missing_local_count", 0),
                        repo_result.get("local_only_count", 0), extra={"category": "AUDIT"},
                    )
            except Exception as exc:
                repo_result = {
                    "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                    "checked_at": iso_now(), "repository": f"{GITHUB_USER}/{GITHUB_REPO}",
                    "branch": GITHUB_BRANCH, "read_only": True,
                }
                with state_lock:
                    runtime["last_repo_audit"] = repo_result
                save_repo_audit_state(repo_result)
                logger.warning("Weekly project source audit could not complete • %s", repo_result["error"], extra={"category": "AUDIT"})

            if github_enabled():
                logger.info("Weekly full-history reconciliation starting • local + GitHub", extra={"category": "AUDIT"})
                # The audit already owns sync_lock; hand that ownership into
                # publication rather than trying to acquire a non-reentrant
                # lock a second time on the same thread.
                ok = publish_to_github_once(deep_audit=True, lock_already_acquired=True)
                status_after = github_sync_status()
                last_at = status_after.get("last_full_audit_at")
                after_utc = trusted_utc_now() or now_utc
                audit_due_after, wait_after, due_reason_after = full_audit_schedule(status_after, after_utc)
                if not audit_due_after:
                    retry_seconds = max(60.0, wait_after)
                    if ok and status_after.get("last_data_sync_complete", True) is False:
                        retry_seconds = 300
                        logger.warning(
                            "Dashboard snapshot is published, but current-day data recovery is partial • missing=%s • retry=5m",
                            ", ".join(status_after.get("missing_required_files") or []), extra={"category": "AUDIT"},
                        )
                    elif ok:
                        logger.info(
                            "Full-history audit passed • files=%s • duration=%.2fs • next=7d",
                            status_after.get("last_full_audit_files", status_after.get("local_files", 0)),
                            time.monotonic() - started, extra={"category": "AUDIT"},
                        )
                    else:
                        logger.warning(
                            "Historical content audit is verified • publication conflict is left to the 5-minute sync worker • next full audit in %.1fh",
                            retry_seconds / 3600.0, extra={"category": "AUDIT"},
                        )
                else:
                    retry_seconds = 300
                    logger.error(
                        "Full-history audit remains incomplete • reason=%s • retry in %ss",
                        due_reason_after, retry_seconds, extra={"category": "AUDIT"},
                    )
            else:
                result = github_sync_engine().audit_local_store()
                last_at = result.get("last_full_audit_at")
                retry_seconds = FULL_AUDIT_INTERVAL if result.get("ok") else 300
                if result.get("ok"):
                    logger.info(
                        "Weekly local data integrity audit passed • checked=%s • duration=%.2fs • next=7d",
                        result.get("files_checked", 0), result.get("duration_seconds", 0), extra={"category": "AUDIT"},
                    )
                else:
                    logger.warning(
                        "Local data integrity audit found %s issue(s) • checked=%s • retry=5m",
                        len(result.get("invalid_files") or {}), result.get("files_checked", 0), extra={"category": "AUDIT"},
                    )
        finally:
            sync_lock.release()

        # A failed pass is not allowed to be repeated continuously. It is
        # recorded as an attempted audit and retried on the next safe window.
        next_deadline_mono = time.monotonic() + retry_seconds
        current_utc = trusted_utc_now()
        with state_lock:
            runtime["last_full_audit_at"] = last_at or runtime.get("last_full_audit_at")
            runtime["next_full_audit_at"] = (
                (current_utc + dt.timedelta(seconds=retry_seconds)).astimezone(IRAN_TZ).isoformat(timespec="seconds")
                if current_utc else None
            )


def start_worker() -> None:
    global worker_started, sync_worker_started, integrity_audit_worker_started, market_worker_started, clock_worker_started
    runtime["last_repo_audit"] = load_repo_audit_state()
    if not clock_worker_started:
        clock_worker_started = True
        threading.Thread(target=trusted_clock_worker_loop, name="pysmarthome-trusted-clock", daemon=True).start()
        logger.info("Trusted network clock worker started • HTTPS quorum refresh=%ss", TRUSTED_CLOCK.refresh_seconds, extra={"category": "CLOCK"})
    if not worker_started:
        worker_started = True
        threading.Thread(target=sensor_worker_loop, name="pysmarthome-sensors", daemon=True).start()
        logger.info("Sensor collector started • interval=%ss • independent of network sync", POLL_INTERVAL, extra={"category": "SYS"})
    if not sync_worker_started:
        sync_worker_started = True
        threading.Thread(target=sync_worker_loop, name="pysmarthome-github-sync", daemon=True).start()
        logger.info(
            "GitHub sync worker started • interval=%ss",
            PUBLISH_INTERVAL, extra={"category": "SYS"},
        )
    if not integrity_audit_worker_started:
        integrity_audit_worker_started = True
        threading.Thread(target=integrity_audit_worker_loop, name="pysmarthome-integrity-audit", daemon=True).start()
        logger.info("Weekly full-history reconciliation scheduler started • interval=%sd • local-only fallback when GitHub is unavailable", FULL_AUDIT_INTERVAL // 86400, extra={"category": "AUDIT"})
    if not market_worker_started:
        load_market_cache()
        market_worker_started = True
        threading.Thread(target=market_worker_loop, name="pysmarthome-market", daemon=True).start()
        logger.info("Market proxy worker started • refresh=%ss • sources=%s", MARKET_REFRESH_SECONDS, len(MARKET_SOURCE_URLS), extra={"category": "MARKET"})

# ------------------------------- flask --------------------------------------
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES + 1024 * 1024

ALLOWED_PUBLIC_FILES = {
    "index.html", "app.js", "style.css", "bg.js", "sw.js",
    "manifest.webmanifest", "icon.svg", "analytics-loader.js",
    "assets/brand/pysmarthome-mark.svg", "assets/brand/sync-shield.svg",
    "assets/weather/sun-cloud.svg", "assets/weather/moon-cloud.svg",
    "assets/nodes/esp32-hub.svg", "assets/nodes/esp32-s3.svg",
}
ALLOWED_DATA_JSON = {"status.json", "outage_schedule.json", "sync_manifest.json"}


def is_loopback_request() -> bool:
    address = request.remote_addr or ""
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return address.lower() == "localhost"


def mutation_is_authorized() -> bool:
    # Loopback access is trusted for normal single-PC operation. If the server
    # is LAN-exposed, remote write operations require a configured admin key.
    if is_loopback_request():
        return True
    supplied = request.headers.get("X-Admin-Key", "")
    return bool(API_ADMIN_KEY and supplied and hmac.compare_digest(supplied, API_ADMIN_KEY))


def is_sensor_csv_name(filename: str) -> bool:
    match = SENSOR_CSV_RE.fullmatch(filename)
    if not match:
        return False
    try:
        dt.date.fromisoformat(match.group(2))
        return True
    except ValueError:
        return False


def validate_sensor_csv(raw: bytes) -> tuple[bool, str]:
    if not raw:
        return False, "The uploaded CSV is empty."
    if len(raw) > MAX_UPLOAD_BYTES:
        return False, "The CSV exceeds the 5 MiB upload limit."
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False, "CSV must be UTF-8 encoded."
    try:
        reader = csv.DictReader(decoded.splitlines())
        headers = {str(h or "").strip().lower() for h in (reader.fieldnames or [])}
        if not {"time", "temperature", "humidity"}.issubset(headers):
            return False, "CSV must contain time, temperature, and humidity columns."
        count = 0
        for row in reader:
            if not row or not any(row.values()):
                continue
            normalized = {str(key or "").strip().lower(): value for key, value in row.items()}
            count += 1
            if count > 150000:
                return False, "The CSV has too many rows (limit: 150,000)."
            try:
                time_value = str(normalized.get("time", "")).strip()
                dt.datetime.strptime(time_value, "%H:%M:%S")
                temperature = float(normalized.get("temperature", ""))
                humidity = float(normalized.get("humidity", ""))
                if not math.isfinite(temperature) or not -40 <= temperature <= 100:
                    return False, f"Invalid temperature in row {count + 1}."
                if not math.isfinite(humidity) or not 0 <= humidity <= 100:
                    return False, f"Invalid humidity in row {count + 1}."
            except (ValueError, TypeError):
                return False, f"Invalid measurement in row {count + 1}."
        if count == 0:
            return False, "CSV does not contain any measurements."
    except csv.Error as exc:
        return False, f"CSV parsing failed: {exc}"
    return True, "ok"

@app.after_request
def headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.get("/")
def root():
    response = send_from_directory(ASSET_DIR, "index.html")
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/api/market")
def api_market():
    """Serve the last valid values and record fresh/stale delivery per sensor."""
    user_agent = request.headers.get("User-Agent", "")
    is_sensor_request = "ESP32-market-client" in user_agent
    client_ip = request.remote_addr or "unknown"
    client_label = "ESP32 node"
    client_board = None
    if is_sensor_request:
        for board, config in BOARDS.items():
            try:
                configured_ip = urlparse(config["url"]).hostname
            except (TypeError, ValueError):
                configured_ip = None
            if configured_ip and configured_ip == client_ip:
                client_label = config["name"]
                client_board = board
                break
        with state_lock:
            if client_board:
                item = market_device_health[client_board]
                item["requests"] += 1
                item["last_request_at"] = iso_now()
            runtime["market_sensor_requests"] = int(runtime.get("market_sensor_requests", 0)) + 1
            runtime["market_sensor_last_request_at"] = iso_now()
            runtime["market_sensor_last_client"] = client_label

    with market_lock:
        snapshot = dict(market_snapshot) if market_snapshot is not None else None
        fetched_at = market_snapshot_fetched_at
        error = market_snapshot_error
    if snapshot is None:
        if is_sensor_request:
            with state_lock:
                runtime["market_sensor_failures"] = int(runtime.get("market_sensor_failures", 0)) + 1
                if client_board:
                    item = market_device_health[client_board]
                    item["failures"] += 1
                    item["last_state"] = "unavailable"
                    item["last_error"] = error
        logger.warning("Prices unavailable to %s", client_label, extra={"category": "MARKET"})
        unavailable = jsonify({"ok": False, "error": "market_snapshot_not_ready", "detail": "No valid market prices are available yet."})
        unavailable.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        return unavailable, 503

    source_age = _market_source_age(snapshot)
    if source_age is None or source_age > MARKET_MAX_AGE_SECONDS:
        snapshot["usd_stale"] = True
        snapshot["gold_stale"] = True
    stale = bool(snapshot.get("usd_stale", True) or snapshot.get("gold_stale", True))
    if is_sensor_request:
        served_at = iso_now()
        with state_lock:
            runtime["market_sensor_successes"] = int(runtime.get("market_sensor_successes", 0)) + 1
            if stale:
                runtime["market_sensor_stale_responses"] = int(runtime.get("market_sensor_stale_responses", 0)) + 1
            else:
                runtime["market_sensor_last_success_at"] = served_at
            if client_board:
                item = market_device_health[client_board]
                item["successes"] += 1
                item["last_served_at"] = served_at
                item["last_state"] = "stale" if stale else "fresh"
                item["last_error"] = None
                item["last_usd_toman"] = snapshot.get("usd_toman")
                item["last_gold18k_toman"] = snapshot.get("gold18k_toman")
                if stale:
                    item["stale_responses"] += 1
                else:
                    item["last_fresh_at"] = served_at
        log_method = logger.warning if stale else logger.info
        log_method(
            "%s received %s prices • USD %s Toman • 18K gold %s Toman/g",
            client_label, "OLD" if stale else "fresh", f"{snapshot['usd_toman']:,}", f"{snapshot['gold18k_toman']:,}",
            extra={"category": "MARKET"},
        )

    response = jsonify(snapshot)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["X-Market-Source-Age"] = str(source_age if source_age is not None else -1)
    response.headers["X-Market-Proxy-Age"] = str(max(0, int(time.monotonic() - fetched_at)))
    return response


@app.get("/api/health")
def api_health():
    with market_lock:
        market_ready = market_snapshot is not None
        market_age = max(0, int(time.monotonic() - market_snapshot_fetched_at)) if market_snapshot_fetched_at else None
        market_error = market_snapshot_error
        market_source = market_snapshot_source
    return jsonify({
        "ok": True,
        "service": "PySmartHome-PC",
        "version": "5.2.1",
        "schema_version": 6,
        "time": iso_now(),
        "server_time_utc": TRUSTED_CLOCK.status().get("server_time_utc"),
        "clock": TRUSTED_CLOCK.status(),
        "timezone": "Asia/Tehran",
        "github_sync_enabled": github_enabled(),
        "github_sync": github_sync_status(),
        "worker_started": worker_started,
        "market_proxy_ready": market_ready,
        "market_proxy_age_seconds": market_age,
        "market_proxy_error": market_error,
        "market_proxy_source": market_source,
        "market_source_count": len(MARKET_SOURCE_URLS),
        "market_cache_persisted": MARKET_CACHE_FILE.is_file(),
        "market_lan_access_enabled": HOST in {"0.0.0.0", "::"},
        "mode": "frozen" if FROZEN else "python",
    })


@app.get("/api/diagnostics")
def api_diagnostics():
    try:
        disk = shutil.disk_usage(DATA_DIR)
        disk_status = {"total_bytes": disk.total, "free_bytes": disk.free, "used_bytes": disk.used}
    except OSError:
        disk_status = None

    # Inventory metadata only; never read whole CSVs on the diagnostics request.
    data_file_count = 0
    data_bytes = 0
    try:
        for item in DATA_DIR.iterdir():
            if item.is_file() and not item.name.endswith((".tmp", ".sync.tmp")):
                try:
                    data_file_count += 1
                    data_bytes += item.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass

    sync_status = github_sync_status()
    with state_lock:
        with market_lock:
            market_copy = dict(market_snapshot) if market_snapshot is not None else None
            market_ready = market_copy is not None
            market_age = max(0, int(time.monotonic() - market_snapshot_fetched_at)) if market_snapshot_fetched_at else None
            market_error = market_snapshot_error
            market_source = market_snapshot_source
            market_state = market_last_result_state
            source_checks_copy = [dict(row) for row in market_source_checks]
        market_source_timestamp = (market_copy or {}).get("source_timestamp") or (market_copy or {}).get("updated_at")
        try:
            trusted_now = trusted_utc_now()
            if trusted_now is None:
                raise ValueError("trusted clock unavailable")
            market_source_age = int((trusted_now - _parse_market_datetime(market_source_timestamp)).total_seconds())
            market_source_stale = market_source_age < -60 or market_source_age > MARKET_MAX_SOURCE_AGE_SECONDS
            market_source_age = max(0, market_source_age)
        except (ValueError, TypeError, OverflowError):
            market_source_age = None
            market_source_stale = True
        market_source_stale = market_source_stale or bool((market_copy or {}).get("usd_stale", True) or (market_copy or {}).get("gold_stale", True))
        with state_lock:
            sensor_health = {
                board: {
                    "name": BOARDS[board]["name"],
                    "online": bool(sensor.get("last_seen_monotonic") and (time.monotonic() - float(sensor["last_seen_monotonic"])) <= NODE_TIMEOUT),
                    "temperature": sensor.get("temperature"), "humidity": sensor.get("humidity"),
                    "last_success": sensor.get("last_success"), "last_error": sensor.get("last_error"),
                    "last_archive_error": sensor.get("last_archive_error"),
                    "last_sample_archived": sensor.get("last_sample_archived", False),
                    "latency_ms": sensor.get("latency_ms"), "samples": sensor.get("samples", 0),
                    "consecutive_failures": sensor.get("consecutive_failures", 0),
                }
                for board, sensor in sensors.items()
            }
            device_health = {board: dict(item) for board, item in market_device_health.items()}
        return jsonify({
            "version": "5.2.1",
            "generated_at": iso_now(),
            "uptime_seconds": max(0, int(time.monotonic() - runtime["started_at_monotonic"])),
            "poll_cycles": runtime["poll_cycles"],
            "last_poll": runtime["last_poll"],
            "last_publish": runtime["last_publish"],
            "publish_ok": runtime["last_publish_ok"],
            "publish_error": runtime["publish_error"],
            "last_sync_attempt_at": runtime.get("last_sync_attempt_at"),
            "last_sync_success_at": runtime.get("last_sync_success_at") or sync_status.get("last_success_at"),
            "last_sync_error": runtime.get("last_sync_error") or sync_status.get("last_error"),
            "market_proxy_ready": market_ready,
            "market_proxy_age_seconds": market_age,
            "market_proxy_error": market_error,
            "market_proxy_source": market_source,
            "market_last_result_state": market_state,
            "market_source_checks": source_checks_copy,
            "market_prices": {
                "usd_toman": (market_copy or {}).get("usd_toman"),
                "gold18k_toman": (market_copy or {}).get("gold18k_toman"),
                "updated_at": (market_copy or {}).get("updated_at"),
                "source_timestamp": market_source_timestamp,
                "usd_stale": (market_copy or {}).get("usd_stale"),
                "gold_stale": (market_copy or {}).get("gold_stale"),
            },
            "market_devices": device_health,
            "sensor_health": sensor_health,
            "market_source_count": len(MARKET_SOURCE_URLS),
            "market_source_timestamp": market_source_timestamp,
            "market_source_age_seconds": market_source_age,
            "market_source_stale": market_source_stale,
            "market_max_source_age_seconds": MARKET_MAX_SOURCE_AGE_SECONDS,
            "market_consecutive_failures": market_consecutive_failures,
            "market_last_attempt_at": (
                iso_from_monotonic(market_last_attempt_at) if market_last_attempt_at else None
            ),
            "market_cache_persisted": MARKET_CACHE_FILE.is_file(),
            "market_sensor_requests": runtime.get("market_sensor_requests", 0),
            "market_sensor_successes": runtime.get("market_sensor_successes", 0),
            "market_sensor_failures": runtime.get("market_sensor_failures", 0),
            "market_sensor_stale_responses": runtime.get("market_sensor_stale_responses", 0),
            "market_sensor_last_request_at": runtime.get("market_sensor_last_request_at"),
            "market_sensor_last_success_at": runtime.get("market_sensor_last_success_at"),
            "market_sensor_last_client": runtime.get("market_sensor_last_client"),
            "market_refresh_seconds": MARKET_REFRESH_SECONDS,
            "market_last_attempt_at": (
                iso_from_monotonic(market_last_attempt_at) if market_last_attempt_at else None
            ),
            "market_next_refresh_in_seconds": max(
                0, MARKET_REFRESH_SECONDS - int(time.monotonic() - market_last_attempt_at)
            ) if market_last_attempt_at else 0,
            "market_max_age_seconds": MARKET_MAX_AGE_SECONDS,
            "market_lan_access_enabled": HOST in {"0.0.0.0", "::"},
            "host": HOST,
            "port": PORT,
            "poll_interval_seconds": POLL_INTERVAL,
            "publish_interval_seconds": PUBLISH_INTERVAL,
            "full_audit_interval_seconds": FULL_AUDIT_INTERVAL,
            "last_full_audit_at": sync_status.get("last_full_audit_at"),
            "next_full_audit_at": runtime.get("next_full_audit_at"),
            "last_repo_audit": runtime.get("last_repo_audit"),
            "last_data_repair": runtime.get("last_data_repair"),
            "last_data_sync_complete": sync_status.get("last_data_sync_complete", True),
            "missing_required_files": list(sync_status.get("missing_required_files") or []),
            "sync_in_progress": runtime.get("sync_in_progress", False),
            "sync_started_at": runtime.get("sync_started_at"),
            "last_sync_duration_seconds": runtime.get("last_sync_duration_seconds"),
            "last_sync_result": runtime.get("last_sync_result"),
            "node_timeout_seconds": NODE_TIMEOUT,
            "github_sync_enabled": github_enabled(),
            "clock": TRUSTED_CLOCK.status(),
            "github_sync": sync_status,
            "sync_manifest_present": SYNC_MANIFEST_FILE.is_file(),
            "data_file_count": data_file_count,
            "data_bytes": data_bytes,
            "admin_key_configured": bool(API_ADMIN_KEY),
            "disk": disk_status,
        })


@app.get("/api/logs")
def api_logs():
    """Return recent structured server events for the local operations console."""
    try:
        after_id = max(0, int(request.args.get("after", "0")))
        limit = max(1, min(1000, int(request.args.get("limit", "250"))))
    except (TypeError, ValueError):
        return jsonify({"error": "after and limit must be integers"}), 400
    return jsonify(log_buffer.snapshot(after_id=after_id, limit=limit))


@app.get("/api/dashboard")
def api_dashboard():
    with state_lock:
        now_mono = time.monotonic()
        return jsonify({
            "time": iso_now(),
            "server_time_utc": TRUSTED_CLOCK.status().get("server_time_utc"),
            "clock": TRUSTED_CLOCK.status(),
            "timezone": "Asia/Tehran",
            "nodes": {
                board: {
                    "name": cfg["name"],
                    "online": (sensors[board]["last_seen_monotonic"] > 0 and (now_mono - float(sensors[board]["last_seen_monotonic"])) <= NODE_TIMEOUT),
                    "temperature": sensors[board]["temperature"],
                    "humidity": sensors[board]["humidity"],
                    "last_seen": sensors[board]["last_success"],
                    "last_sample_archived": sensors[board].get("last_sample_archived", False),
                    "last_archive_error": sensors[board].get("last_archive_error"),
                    "last_error": sensors[board]["last_error"],
                    "latency_ms": sensors[board]["latency_ms"],
                    "samples": sensors[board]["samples"],
                    "consecutive_failures": sensors[board]["consecutive_failures"],
                }
                for board, cfg in BOARDS.items()
            },
            "server": {
                "uptime_seconds": max(0, int(now_mono - runtime["started_at_monotonic"])),
                "last_poll": runtime["last_poll"],
                "last_publish": runtime["last_publish"],
                "publish_ok": runtime["last_publish_ok"],
                "publish_error": runtime["publish_error"],
                "last_sync_attempt_at": runtime.get("last_sync_attempt_at"),
                "last_sync_success_at": runtime.get("last_sync_success_at"),
                "last_sync_error": runtime.get("last_sync_error"),
                "poll_cycles": runtime["poll_cycles"],
                "sync_in_progress": runtime.get("sync_in_progress", False),
                "sync_started_at": runtime.get("sync_started_at"),
                "last_sync_duration_seconds": runtime.get("last_sync_duration_seconds"),
                "last_full_audit_at": runtime.get("last_full_audit_at"),
                "next_full_audit_at": runtime.get("next_full_audit_at"),
                "last_sync_result": runtime.get("last_sync_result"),
                "sync": github_sync_status(),
            },
            "config": {
                "temperature_alert_c": TEMP_ALERT_THRESHOLD,
                "poll_interval_s": POLL_INTERVAL,
                "node_timeout_s": NODE_TIMEOUT,
                "local_mode": True,
            },
        })


@app.get("/api/data")
def api_data():
    board = request.args.get("board", "esp32_1")
    range_name = request.args.get("range", "daily")
    requested_date = request.args.get("date")
    if not requested_date and not TRUSTED_CLOCK.is_trusted():
        return jsonify({"error": "trusted server time is unavailable; an explicit date is required"}), 503
    date_value = requested_date or today().isoformat()
    if board not in BOARDS:
        return jsonify({"error": "invalid board"}), 400
    if not valid_date(date_value):
        return jsonify({"error": "invalid date"}), 400
    if range_name not in {"daily", "yesterday", "weekly", "monthly"}:
        return jsonify({"error": "invalid range"}), 400
    dates = date_range_for(range_name, dt.date.fromisoformat(date_value))
    data: list[dict[str, Any]] = []
    for d in dates:
        data.extend(read_samples(board, d.isoformat()))
    return jsonify({"board": board, "range": range_name, "date": date_value, "count": len(data), "data": data})


@app.get("/api/outage")
def api_outage():
    ensure_outage_schedule()
    with state_lock:
        return jsonify({
            "generated_at": iso_now(),
            "timezone": "Asia/Tehran",
            "cycle": {
                "duration_minutes": OUTAGE_DURATION_MINUTES,
                "slots": [f"{h:02d}:00" for h in SLOTS],
                "skip_friday": True,
            },
            "schedule": dict(outage_schedule),
        })


@app.post("/api/outage/update")
def api_outage_update():
    if not TRUSTED_CLOCK.is_trusted():
        return jsonify({"error": "trusted server time is unavailable; schedule updates are temporarily disabled"}), 503
    if not mutation_is_authorized():
        return jsonify({"error": "remote write access is locked; configure PYSMART_HOME_ADMIN_KEY and send X-Admin-Key"}), 403
    payload = request.get_json(silent=True) or {}
    date_value = payload.get("date")
    start = payload.get("start")
    end = payload.get("end")
    try:
        new_schedule = update_outage_from_reference(str(date_value), str(start), str(end))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    published = publish_to_github_once()
    return jsonify({"ok": True, "published": published, "schedule": new_schedule})


@app.get("/api/datetime")
def api_datetime():
    now = TRUSTED_CLOCK.now_iran() if TRUSTED_CLOCK.is_trusted() else None
    if now is None:
        return jsonify({"error": "trusted network time is not verified", "clock": TRUSTED_CLOCK.status()}), 503
    now = now.replace(microsecond=0)
    return jsonify({
        "timezone": "Asia/Tehran",
        "iso": now.isoformat(),
        "gregorian": now.strftime("%Y-%m-%d %H:%M:%S"),
        "trusted": True,
        "clock": TRUSTED_CLOCK.status(),
        "shamsi": None,  # frontend uses Intl Persian calendar with Latin digits
    })


@app.get("/api/sync/status")
def api_sync_status():
    status = github_sync_status()
    status["local_manifest_present"] = SYNC_MANIFEST_FILE.is_file()
    status["local_data_files"] = sum(1 for path in DATA_DIR.iterdir() if path.is_file() and (is_sensor_csv_name(path.name) or path.name in ALLOWED_DATA_JSON))
    return jsonify(status)


@app.post("/api/sync/run")
def api_sync_run():
    if not mutation_is_authorized():
        return jsonify({"ok": False, "error": "remote write access is locked; configure PYSMART_HOME_ADMIN_KEY and send X-Admin-Key"}), 403
    ok = publish_to_github_once()
    result = github_sync_status()
    payload = {"ok": ok, "sync": result}
    return jsonify(payload), (200 if ok else 503)


@app.get("/api/files")
def api_files():
    """List permitted data files. No arbitrary filesystem paths are exposed."""
    files = []
    try:
        for path in DATA_DIR.iterdir():
            if not path.is_file():
                continue
            if not (is_sensor_csv_name(path.name) or path.name in ALLOWED_DATA_JSON):
                continue
            stat = path.stat()
            files.append({
                "name": path.name,
                "size_bytes": stat.st_size,
                "modified_at": dt.datetime.fromtimestamp(stat.st_mtime, IRAN_TZ).isoformat(timespec="seconds"),
                "modified_at_source": "filesystem metadata (display-only; not used for validation)",
                "kind": "csv" if path.suffix.lower() == ".csv" else "json",
                "deletable": is_sensor_csv_name(path.name),
            })
    except OSError as exc:
        return jsonify({"error": f"could not list data files: {exc}"}), 500
    files.sort(key=lambda item: item["name"], reverse=True)
    return jsonify({"count": len(files), "files": files})


@app.get("/api/download")
def api_download():
    filename = secure_filename(request.args.get("name", ""))
    if not (is_sensor_csv_name(filename) or filename in ALLOWED_DATA_JSON):
        return jsonify({"error": "file is not available for download"}), 400
    path = DATA_DIR / filename
    if not path.is_file():
        return jsonify({"error": "file not found"}), 404
    return send_from_directory(DATA_DIR, filename, as_attachment=True, conditional=True)


@app.post("/api/upload")
def api_upload():
    if not mutation_is_authorized():
        return jsonify({"error": "remote write access is locked; configure PYSMART_HOME_ADMIN_KEY and send X-Admin-Key"}), 403
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "choose a CSV file first"}), 400
    filename = secure_filename(uploaded.filename)
    if not is_sensor_csv_name(filename):
        return jsonify({"error": "filename must match esp32_1_YYYY-MM-DD.csv or esp32_s3_YYYY-MM-DD.csv"}), 400
    raw = uploaded.read(MAX_UPLOAD_BYTES + 1)
    try:
        raw = canonicalize_sensor_csv(raw)
    except ValueError as exc:
        return jsonify({"error": f"CSV could not be normalized: {exc}"}), 400
    valid, reason = validate_sensor_csv(raw)
    if not valid:
        return jsonify({"error": reason}), 400
    now_utc = trusted_utc_now()
    if now_utc is None:
        return jsonify({"error": "trusted network time is unavailable; timestamped CSV uploads are paused"}), 503
    try:
        validate_managed_file(filename, raw, now_utc=now_utc)
    except ValueError as exc:
        return jsonify({"error": f"CSV timestamp validation failed: {exc}"}), 400
    destination = DATA_DIR / filename
    overwrite = request.form.get("overwrite", "false").lower() in {"1", "true", "yes", "on"}
    temp_name = None
    try:
        # Serialize uploads with the sensor writer and sync repairer so a
        # concurrent poll cannot append to a file while it is being replaced.
        with data_lock:
            if destination.exists() and not overwrite:
                return jsonify({"error": "file already exists; enable overwrite to replace it"}), 409
            with tempfile.NamedTemporaryFile(mode="wb", prefix=".upload-", suffix=".tmp", dir=DATA_DIR, delete=False) as fh:
                temp_name = fh.name
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_name, destination)
    except OSError as exc:
        if temp_name:
            try:
                Path(temp_name).unlink(missing_ok=True)
            except OSError:
                pass
        return jsonify({"error": f"could not save file: {exc}"}), 500
    return jsonify({"ok": True, "name": filename, "size_bytes": len(raw), "sync_queued": True}), 201


@app.delete("/api/files/<path:filename>")
def api_delete_file(filename: str):
    if not mutation_is_authorized():
        return jsonify({"error": "remote write access is locked; configure PYSMART_HOME_ADMIN_KEY and send X-Admin-Key"}), 403
    safe = secure_filename(filename)
    if safe != filename or not is_sensor_csv_name(safe):
        return jsonify({"error": "only sensor CSV files can be deleted"}), 400
    path = DATA_DIR / safe
    if not path.is_file():
        return jsonify({"error": "file not found"}), 404
    try:
        with data_lock:
            path.unlink()
    except OSError as exc:
        return jsonify({"error": f"could not delete file: {exc}"}), 500
    return jsonify({"ok": True, "deleted": safe, "local_only": True, "remote_backup_retained": True, "note": "The next reconciliation may restore this file from its GitHub backup."})


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "request is too large; upload limit is 5 MiB"}), 413


@app.route("/<path:path>")
def public_files(path: str):
    if path in ALLOWED_PUBLIC_FILES:
        response = send_from_directory(ASSET_DIR, path)
        if path in {"index.html", "app.js", "style.css", "sw.js", "manifest.webmanifest"}:
            response.headers["Cache-Control"] = "no-cache"
        return response
    # Expose only the exact public data formats used by the static dashboard.
    # Never serve arbitrary files that happen to be placed inside DATA_DIR.
    if path.startswith("data/"):
        relative = Path(path[5:])
        if len(relative.parts) == 1 and (is_sensor_csv_name(relative.name) or relative.name in ALLOWED_DATA_JSON):
            return send_from_directory(DATA_DIR, relative.name)
    return jsonify({"error": "not found"}), 404



def run_http_server() -> None:
    """Run the same threaded WSGI server in CLI and desktop modes."""
    start_worker()
    try:
        from waitress import serve
        logger.info("HTTP runtime: Waitress production WSGI • threads=12", extra={"category": "SYS"})
        serve(app, host=HOST, port=PORT, threads=12, channel_timeout=30)
    except ImportError:
        logger.warning(
            "Waitress is missing; using Flask development server. Run PySmartHome-Launcher.bat to repair dependencies.",
            extra={"category": "SYS"},
        )
        app.run(host=HOST, port=PORT, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    logger.info("PySmartHome-PC starting", extra={"category": "SYS"})
    logger.info("Server: http://%s:%s", HOST, PORT, extra={"category": "SYS"})
    logger.info("Room 1 endpoint: %s", ESP32_HUB_URL, extra={"category": "CFG"})
    logger.info("Room 2 endpoint: %s", ESP32_S3_URL, extra={"category": "CFG"})
    logger.info("Iran time zone: Asia/Tehran (UTC+03:30)", extra={"category": "TIME"})
    logger.info(
        "GitHub sync credentials: %s • source=%s",
        "configured" if github_enabled() else "not configured",
        GITHUB_TOKEN_SOURCE,
        extra={"category": "SYNC"},
    )
    logger.info("Network exposure: %s", "LAN bind enabled • run tools/enable_lan_firewall.ps1 as Administrator" if HOST in {"0.0.0.0", "::"} else "loopback-only", extra={"category": "SEC"})
    if HOST not in {"0.0.0.0", "::"}:
        logger.warning("Market LAN access is disabled • set PYSMART_HOME_LAN_ACCESS=1 and restart", extra={"category": "MARKET"})
    logger.info("Outage reference: today 13:00–15:00 • Friday skipped", extra={"category": "OUTAGE"})
    logger.info("Runtime cadence: sensors=10s • GitHub sync=5m • full data audit=7d", extra={"category": "SYS"})
    run_http_server()
