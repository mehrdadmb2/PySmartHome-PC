"""Conflict-safe two-way reconciliation between local sensor history and GitHub.

The engine is deliberately conservative: it never deletes a valid remote data
file. Invalid future-dated filenames are first copied byte-for-byte into a
quarantine path and only their SHA-verified active path is removed in the same
Git commit. Sensor CSV rows are merged append-only; manifests detect truncation.
Network and ref-update failures leave local files untouched except for safe
repairs from validated copies.
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import hashlib
import json
import logging
import os
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests

from sync_core import (
    build_manifest,
    canonicalize_sensor_csv,
    git_blob_sha,
    is_sensor_csv_name,
    merge_json_data,
    merge_sensor_csv,
    parse_sensor_csv,
    serialize_sensor_rows,
    summarize_timestamp_conflicts,
    validate_json_data,
    validate_managed_file,
    validate_sensor_filename_date,
)

MANIFEST_NAME = "sync_manifest.json"
STATE_NAME = ".sync-state.json"
JSON_DATA_NAMES = {"status.json", "outage_schedule.json"}


class GitHubSyncError(RuntimeError):
    pass


class GitHubRefConflict(GitHubSyncError):
    pass


class GitHubAuthenticationError(GitHubSyncError):
    """The configured token was rejected; retrying it cannot fix the problem."""

    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


class GitHubPermissionError(GitHubSyncError):
    """The token is authenticated but lacks permission for this operation."""


class GitHubSyncEngine:
    def __init__(
        self,
        data_dir: Path,
        owner: str,
        repo: str,
        branch: str,
        token: str,
        timeout: int = 8,
        session: requests.Session | None = None,
        logger: logging.Logger | None = None,
        io_lock: threading.RLock | threading.Lock | None = None,
        max_ref_attempts: int = 3,
        clock_now: Callable[[], dt.datetime | None] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.owner = owner
        self.repo = repo
        self.branch = branch
        self.token = token
        self.timeout = max(3, int(timeout))
        self.session = session or requests.Session()
        self.logger = logger or logging.getLogger("pysmarthome.sync")
        self.io_lock = io_lock or threading.RLock()
        self.max_ref_attempts = max(1, min(5, int(max_ref_attempts)))
        self.clock_now = clock_now
        self._last_commit_paths: list[str] = []
        # Remote files rejected only because their filename date is in the
        # future are preserved here, then copied to GitHub quarantine and
        # removed from the active data namespace in the same commit.
        self._pending_remote_quarantine: dict[str, dict[str, Any]] = {}
        self._last_quarantined_remote_files: list[str] = []
        self.api_base = f"https://api.github.com/repos/{owner}/{repo}"
        self.state_path = self.data_dir / STATE_NAME

    @staticmethod
    def _managed_name(name: str) -> bool:
        return is_sensor_csv_name(name) or name in JSON_DATA_NAMES

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "PySmartHome-PC/5.2.1",
        }

    def _now_utc(self) -> dt.datetime:
        """Use the injected trusted clock in the PC service; CI can use UTC OS time."""
        value = self.clock_now() if self.clock_now else dt.datetime.now(dt.timezone.utc)
        if value is None:
            raise GitHubSyncError("Trusted network time is unavailable; refusing timestamp-sensitive reconciliation")
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc)

    def _iso_now(self) -> str:
        return self._now_utc().replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _validate_sensor_filename_date(self, name: str) -> dt.date:
        return validate_sensor_filename_date(name, now_utc=self._now_utc())

    def _validate_managed_file(self, name: str, raw: bytes) -> dict[str, Any]:
        return validate_managed_file(name, raw, now_utc=self._now_utc())

    def _merge_json_data(self, name: str, local_raw: bytes, remote_raw: bytes) -> bytes:
        return merge_json_data(name, local_raw, remote_raw, now_utc=self._now_utc())

    def _build_manifest(
        self,
        files: dict[str, bytes],
        cached_manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return build_manifest(files, cached_manifest=cached_manifest, now_utc=self._now_utc())

    def _request(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        accepted: tuple[int, ...] = (200, 201),
    ) -> requests.Response:
        url = f"{self.api_base}/{endpoint.lstrip('/')}"
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = self.session.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=payload,
                    timeout=(min(5, self.timeout), self.timeout),
                )
                if response.status_code in accepted:
                    return response
                if response.status_code == 401:
                    try:
                        detail = response.json().get("message", "Bad credentials")
                    except Exception:
                        detail = "Bad credentials"
                    raise GitHubAuthenticationError(
                        "GitHub rejected the configured token (HTTP 401: "
                        f"{detail}). Replace PYSMART_GITHUB_TOKEN in .env or config.txt "
                        "with a valid token, then restart PySmartHome-PC."
                    )
                if response.status_code in (408, 425, 429) or response.status_code >= 500:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = min(8.0, max(0.5, float(retry_after))) if retry_after else min(6.0, 1.5 * attempt)
                    except ValueError:
                        delay = min(6.0, 1.5 * attempt)
                    last_error = GitHubSyncError(f"GitHub HTTP {response.status_code} for {method} {endpoint}")
                    if attempt < 3:
                        time.sleep(delay + random.uniform(0, 0.25))
                        continue
                if response.status_code in (409, 422) and method.upper() == "PATCH" and "git/refs/" in endpoint:
                    raise GitHubRefConflict("GitHub branch changed during sync; retrying against latest head")
                # A 403 may mean a rate limit, a temporary authentication
                # lockout after repeated invalid credentials, or real permissions.
                try:
                    detail = response.json().get("message", "")
                except Exception:
                    detail = ""
                detail_lower = str(detail).lower()
                if response.status_code == 403 and response.headers.get("X-RateLimit-Remaining") == "0":
                    reset = response.headers.get("X-RateLimit-Reset")
                    try:
                        wait_seconds = max(0, int(reset) - int(self._now_utc().timestamp())) if reset else 60
                    except ValueError:
                        wait_seconds = 60
                    raise GitHubSyncError(f"GitHub API rate limit reached; retry after approximately {wait_seconds}s")
                if response.status_code == 403 and ("rate limit" in detail_lower or "secondary rate" in detail_lower or "abuse detection" in detail_lower):
                    raise GitHubSyncError(f"GitHub API is temporarily rate-limiting requests: {str(detail)[:220]}")
                if response.status_code == 403 and ("bad credentials" in detail_lower or "invalid token" in detail_lower or "authentication failed" in detail_lower):
                    raise GitHubAuthenticationError(
                        "GitHub temporarily rejected authentication (HTTP 403). Replace the token if it was revoked or expired; "
                        "then restart PySmartHome-PC. GitHub may temporarily block authentication after repeated invalid-token requests.",
                        status_code=403,
                    )
                if response.status_code == 403:
                    raise GitHubPermissionError(
                        "GitHub authenticated the request but denied access (HTTP 403). "
                        "Check that the token is limited to the correct repository and has "
                        "Contents: Read and write permission."
                        f"{(' GitHub: ' + str(detail)) if detail else ''}"
                    )
                raise GitHubSyncError(f"GitHub HTTP {response.status_code} for {method} {endpoint}{': ' + str(detail) if detail else ''}")
            except GitHubRefConflict:
                raise
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(min(6.0, 1.25 * (2 ** (attempt - 1))) + random.uniform(0, 0.25))
                    continue
            except requests.RequestException as exc:
                last_error = exc
                break
        raise GitHubSyncError(f"GitHub request failed ({method} {endpoint}): {last_error or 'unknown network error'}")

    def _get_branch_tree(self) -> tuple[str, str, dict[str, dict[str, Any]]]:
        encoded_branch = quote(self.branch, safe="")
        ref = self._request("GET", f"git/ref/heads/{encoded_branch}").json()
        head_sha = ref.get("object", {}).get("sha")
        if not head_sha:
            raise GitHubSyncError("GitHub did not return the configured branch head")
        commit = self._request("GET", f"git/commits/{head_sha}").json()
        tree_sha = commit.get("tree", {}).get("sha")
        if not tree_sha:
            raise GitHubSyncError("GitHub did not return the current commit tree")
        tree = self._request("GET", f"git/trees/{tree_sha}?recursive=1").json()
        if tree.get("truncated"):
            raise GitHubSyncError("GitHub returned a truncated repository tree; refusing an incomplete sync")
        entries: dict[str, dict[str, Any]] = {}
        for item in tree.get("tree", []):
            path = item.get("path", "")
            if not isinstance(path, str) or not path.startswith("data/") or item.get("type") != "blob":
                continue
            name = path[5:]
            if (name == MANIFEST_NAME or self._managed_name(name)
                    or name.startswith("_quarantine/")):
                entries[name] = item
        return head_sha, tree_sha, entries

    def _get_blob(self, sha: str) -> bytes:
        payload = self._request("GET", f"git/blobs/{sha}").json()
        encoded = payload.get("content")
        if payload.get("encoding") != "base64" or not isinstance(encoded, str):
            raise GitHubSyncError(f"GitHub blob {sha[:12]} did not return base64 content")
        try:
            return base64.b64decode("".join(encoded.split()), validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise GitHubSyncError(f"GitHub blob {sha[:12]} contains invalid base64 data") from exc

    def _load_local_manifest(self) -> dict[str, Any]:
        try:
            manifest = json.loads((self.data_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
            if manifest.get("schema_version") == 1 and isinstance(manifest.get("files"), dict):
                return manifest
        except (OSError, json.JSONDecodeError, TypeError, AttributeError):
            pass
        return {}

    def _read_local_files(self, force_validate: bool = False) -> tuple[dict[str, bytes], dict[str, str]]:
        """Take a stable byte snapshot; never hold the sensor write lock while parsing.

        Full 7-day audits may parse large historical CSV files. Validation is
        intentionally outside ``io_lock`` so the ten-second sensor collector
        can continue appending new samples while an audit runs.
        """
        files: dict[str, bytes] = {}
        invalid: dict[str, str] = {}
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.io_lock:
            try:
                paths = list(self.data_dir.iterdir())
                cached_manifest = self._load_local_manifest()
            except OSError as exc:
                raise GitHubSyncError(f"Cannot scan local data directory: {exc}") from exc
        cached_entries = cached_manifest.get("files", {})

        for path in paths:
            if not path.is_file() or not self._managed_name(path.name):
                continue
            try:
                # Lock only for the actual read. A concurrent append either
                # happens before this snapshot or after it; it is never torn.
                with self.io_lock:
                    raw = path.read_bytes()
                cached = cached_entries.get(path.name)
                cached_hash = cached.get("sha256") if isinstance(cached, dict) else None
                cached_size = cached.get("size_bytes") if isinstance(cached, dict) else None
                digest = hashlib.sha256(raw).hexdigest()
                is_current_day = False
                if is_sensor_csv_name(path.name):
                    trusted_now = self._now_utc()
                    file_date = self._validate_sensor_filename_date(path.name)
                    iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                    is_current_day = file_date == trusted_now.astimezone(iran_tz).date()
                is_trusted_unchanged = (
                    not force_validate
                    and not is_current_day
                    and isinstance(cached_hash, str)
                    and digest == cached_hash
                    and (cached_size is None or cached_size == len(raw))
                    and b"\x00" not in raw
                )
                if not is_trusted_unchanged:
                    self._validate_managed_file(path.name, raw)
                files[path.name] = raw
            except (OSError, ValueError) as exc:
                invalid[path.name] = str(exc)
        return files, invalid

    def _write_local_file(self, name: str, raw: bytes) -> bool:
        if not self._managed_name(name):
            raise GitHubSyncError(f"Refusing to write unsupported data path: {name}")
        destination = self.data_dir / name
        temporary = self.data_dir / f".{name}.{os.getpid()}.sync.tmp"
        with self.io_lock:
            # A sensor poll may have appended a row while the network request was
            # running. Merge that newest on-disk copy before replacing anything.
            if destination.is_file():
                try:
                    current = destination.read_bytes()
                    # Exact byte equality is already the strongest possible
                    # proof that the local file matches the selected payload.
                    # Return before merge_sensor_csv: CSV serialization normalizes
                    # numeric formatting (for example 22.0 -> 22.00), which must
                    # never rewrite an otherwise identical historical file.
                    if current == raw and b"\x00" not in current:
                        self._validate_managed_file(name, current)
                        return False
                    self._validate_managed_file(name, current)
                    if name.endswith(".csv"):
                        raw, _ = merge_sensor_csv(current, raw)
                    else:
                        raw = self._merge_json_data(name, current, raw)
                except (OSError, ValueError) as current_error:
                    if name.endswith(".csv"):
                        try:
                            # A concurrent poll can append to a damaged CSV
                            # after the sync snapshot. Quarantine that exact
                            # newer byte sequence, salvage its valid rows, and
                            # union them with the verified remote/repaired copy.
                            if isinstance(current_error, ValueError):
                                self._quarantine_bytes(name, current, "invalid_before_merge", details={"validation_error": str(current_error)})
                            rows = self._salvage_sensor_rows(current)
                            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                            file_date = dt.date.fromisoformat(name.rsplit("_", 1)[1][:-4])
                            iran_now = self._now_utc().astimezone(iran_tz)
                            if file_date == iran_now.date():
                                cutoff = iran_now + dt.timedelta(seconds=120)
                                rows = [r for r in rows if dt.datetime.combine(file_date, dt.time.fromisoformat(r["time"]), tzinfo=iran_tz) <= cutoff]
                            if rows:
                                salvage_raw = serialize_sensor_rows(rows)
                                self._validate_managed_file(name, salvage_raw)
                                raw, _ = merge_sensor_csv(salvage_raw, raw)
                        except (OSError, ValueError):
                            # The verified incoming bytes still win; the exact
                            # pre-merge local version remains in quarantine.
                            pass
            if destination.is_file():
                try:
                    if destination.read_bytes() == raw:
                        return False
                except OSError:
                    pass
            try:
                with temporary.open("wb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, destination)
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        return True

    def _write_manifest_local(self, raw: bytes) -> None:
        temporary = self.data_dir / f".{MANIFEST_NAME}.{os.getpid()}.tmp"
        with self.io_lock:
            with temporary.open("wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.data_dir / MANIFEST_NAME)

    def _load_remote_manifest(self, tree: dict[str, dict[str, Any]]) -> dict[str, Any]:
        item = tree.get(MANIFEST_NAME)
        if not item or not item.get("sha"):
            return {}
        try:
            payload = json.loads(self._get_blob(item["sha"]).decode("utf-8-sig"))
            if not isinstance(payload, dict) or payload.get("schema_version") != 1 or not isinstance(payload.get("files"), dict):
                raise ValueError("unsupported manifest schema")
            return payload
        except (GitHubSyncError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self.logger.warning("Repository sync manifest is unreadable; full verification will be used", extra={"category": "SYNC"})
            return {}

    def _expected_backup(self, expected: dict[str, Any] | None) -> bytes | None:
        sha = expected.get("git_blob_sha") if isinstance(expected, dict) else None
        if not isinstance(sha, str) or len(sha) != 40:
            return None
        try:
            return self._get_blob(sha)
        except GitHubSyncError:
            return None

    def _stamp_sync_status(
        self,
        files: dict[str, bytes],
        missing_required: list[str],
        state: dict[str, Any],
        partial_warning: str | None,
    ) -> None:
        """Publish the outcome of this transaction inside the same snapshot.

        The status file is committed together with CSVs, so Pages never sees a
        permanent `sync_in_progress=true` marker or a prior cycle's success
        state after a partial repair.
        """
        raw = files.get("status.json")
        if raw is None:
            if not missing_required:
                # Standalone/test deployments may synchronize CSVs before the
                # first dashboard snapshot has been created. They remain valid.
                return
            raise GitHubSyncError("Cannot publish sync outcome without a valid status.json snapshot")
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("snapshot root must be an object")
            server = payload.setdefault("server", {})
            if not isinstance(server, dict):
                raise ValueError("snapshot server must be an object")
            now_utc = self._now_utc()
            now_text = now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            future_limit = now_utc + dt.timedelta(seconds=120)

            def safe_timestamp(value: Any) -> str | None:
                if not isinstance(value, str) or not value.strip():
                    return None
                try:
                    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=dt.timezone.utc)
                    stamp = stamp.astimezone(dt.timezone.utc)
                    return value if stamp <= future_limit else None
                except ValueError:
                    return None

            # Old snapshots can carry future-dated markers left by a machine
            # clock jump. Clear those fields rather than republishing them as
            # if they were confirmed by the current trusted clock.
            for key in (
                "last_poll", "last_publish", "last_sync_attempt_at",
                "last_successful_sync_at", "last_snapshot_published_at",
                "last_full_audit_at", "publish_attempt_at", "snapshot_created_at",
            ):
                if server.get(key) is not None:
                    server[key] = safe_timestamp(server.get(key))
            for node in (payload.get("nodes") or {}).values():
                if isinstance(node, dict) and node.get("last_seen") is not None:
                    if safe_timestamp(node.get("last_seen")) is None:
                        node["last_seen"] = None
                        node["online"] = False

            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
            is_complete = not bool(missing_required)
            previous_success = safe_timestamp(state.get("last_success_at"))
            payload["generated_at"] = now_text
            server["active_day"] = now_utc.astimezone(iran_tz).date().isoformat()
            server["publish_attempt_at"] = now_text
            server["snapshot_created_at"] = now_text
            server["last_snapshot_published_at"] = now_text
            server["last_sync_attempt_at"] = safe_timestamp(state.get("last_attempt_at")) or now_text
            server["last_successful_sync_at"] = now_text if is_complete else previous_success
            server["last_data_sync_complete"] = is_complete
            server["missing_required_files"] = list(missing_required)
            server["last_sync_error"] = partial_warning
            server["publish_ok"] = True
            server["sync_in_progress"] = False
            inventory: dict[str, Any] = {}
            active_day = server["active_day"]
            for board in ("esp32_1", "esp32_s3"):
                name = f"{board}_{active_day}.csv"
                raw_csv = files.get(name)
                if raw_csv is None:
                    inventory[name] = {"size_bytes": 0, "rows": 0, "sha256": None, "valid": False, "missing": True}
                    continue
                try:
                    details = self._validate_managed_file(name, raw_csv)
                    inventory[name] = {
                        "size_bytes": len(raw_csv),
                        "rows": int(details.get("rows", 0)),
                        "sha256": hashlib.sha256(raw_csv).hexdigest(),
                        "valid": True,
                    }
                except ValueError as validation_error:
                    inventory[name] = {
                        "size_bytes": len(raw_csv), "rows": 0,
                        "sha256": hashlib.sha256(raw_csv).hexdigest(),
                        "valid": False, "validation_error": str(validation_error)[:180],
                    }
            server["active_day_files"] = inventory
            stamped = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            self._validate_managed_file("status.json", stamped)
            self._write_local_file("status.json", stamped)
            files["status.json"] = (self.data_dir / "status.json").read_bytes()
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise GitHubSyncError(f"Could not safely stamp the sync result into status.json: {exc}") from exc

    def _salvage_current_day_remote_csv(
        self, name: str, raw: bytes, validation_error: Exception
    ) -> bytes | None:
        """Recover trustworthy rows from a skewed current-day GitHub CSV.

        The complete remote byte sequence is preserved locally before a
        sanitized copy can be uploaded. Only the trusted current date is
        eligible; future filenames are never auto-renamed or retimestamped.
        """
        if not is_sensor_csv_name(name):
            return None
        try:
            file_date = dt.date.fromisoformat(name.rsplit("_", 1)[1][:-4])
            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
            iran_now = self._now_utc().astimezone(iran_tz)
            if file_date != iran_now.date():
                return None
            rows = self._salvage_sensor_rows(raw)
            cutoff = iran_now + dt.timedelta(seconds=120)
            safe_rows = [
                row for row in rows
                if dt.datetime.combine(file_date, dt.time.fromisoformat(row["time"]), tzinfo=iran_tz) <= cutoff
            ]
            if not safe_rows:
                self._quarantine_bytes(
                    name, raw, "remote_unrecoverable_current_day",
                    details={
                        "validation_error": str(validation_error)[:240],
                        "parsed_rows": len(rows),
                        "trusted_now_iran": iran_now.isoformat(),
                        "action": "no row was safe enough to restore; GitHub original remains untouched",
                    },
                )
                return None
            repaired = serialize_sensor_rows(safe_rows)
            self._validate_managed_file(name, repaired)
            if repaired != raw:
                self._quarantine_bytes(
                    name, raw, "remote_current_day_recovery",
                    details={
                        "validation_error": str(validation_error)[:240],
                        "original_bytes": len(raw),
                        "salvaged_rows": len(safe_rows),
                        "discarded_or_normalized_rows": max(0, len(rows) - len(safe_rows)),
                        "trusted_now_iran": iran_now.isoformat(),
                    },
                )
                self.logger.warning(
                    "Recovered %s from validated GitHub rows; unmodified remote original was preserved in local quarantine",
                    name, extra={"category": "SYNC"},
                )
            return repaired
        except (ValueError, OSError, TypeError):
            return None

    def _schedule_remote_quarantine(
        self,
        name: str,
        raw: bytes,
        remote_sha: str,
        reason: str,
        *,
        details: dict[str, Any] | None = None,
        delete_active: bool,
    ) -> None:
        """Preserve an inspected remote blob locally and schedule an atomic
        GitHub quarantine copy. Active-path removal is explicit and opt-in.

        The inspected SHA must match the exact bytes before anything is queued;
        _commit_changes checks it again against the current tree before commit.
        """
        if not isinstance(raw, bytes) or git_blob_sha(raw) != str(remote_sha):
            raise GitHubSyncError(f"Remote quarantine bytes do not match the inspected blob SHA: {name}")
        self._quarantine_bytes(name, raw, reason, details=details)
        existing = self._pending_remote_quarantine.get(name)
        if existing and existing.get("remote_sha") != remote_sha:
            raise GitHubSyncError(f"Two different remote revisions were scheduled for quarantine: {name}")
        self._pending_remote_quarantine[name] = {
            "raw": raw,
            "remote_sha": str(remote_sha),
            "reason": reason,
            "details": details or {},
            "delete_active": bool(delete_active),
        }

    def _remote_data_for(
        self,
        name: str,
        local_raw: bytes | None,
        remote_item: dict[str, Any] | None,
        expected: dict[str, Any] | None,
    ) -> bytes | None:
        if remote_item and remote_item.get("sha"):
            remote_sha = str(remote_item["sha"])
            local_sha = git_blob_sha(local_raw) if local_raw is not None else None
            expected_git_sha = expected.get("git_blob_sha") if isinstance(expected, dict) else None
            expected_sha256 = expected.get("sha256") if isinstance(expected, dict) else None
            local_matches_manifest = bool(local_raw is not None and expected_sha256 and hashlib.sha256(local_raw).hexdigest() == expected_sha256)
            remote_matches_manifest = bool(expected_git_sha and remote_sha == expected_git_sha)

            if local_raw is not None and local_sha == remote_sha:
                current = local_raw
            elif local_matches_manifest and remote_matches_manifest:
                return local_raw
            else:
                current = self._get_blob(remote_sha)

            try:
                self._validate_managed_file(name, current)
            except ValueError as validation_error:
                # Current-day CSVs may contain valid samples followed by a
                # future-time tail written while a board/PC clock was skewed.
                # Preserve the exact remote blob before keeping only verifiable
                # rows. Historical/future-named files are never retimestamped.
                salvaged = self._salvage_current_day_remote_csv(name, current, validation_error)
                if salvaged is not None:
                    if salvaged != current:
                        iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                        self._schedule_remote_quarantine(
                            name, current, remote_sha, "remote_current_day_recovery",
                            details={
                                "validation_error": str(validation_error)[:240],
                                "recovered_bytes": len(salvaged),
                                "trusted_iran_date": self._now_utc().astimezone(iran_tz).date().isoformat(),
                                "action": "preserve exact remote bytes in quarantine and replace active file with verified rows",
                            },
                            delete_active=False,
                        )
                    current = salvaged
                else:
                    if is_sensor_csv_name(name):
                        try:
                            file_date = dt.date.fromisoformat(name.rsplit("_", 1)[1][:-4])
                            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                            iran_now = self._now_utc().astimezone(iran_tz)
                            if file_date > iran_now.date():
                                details = {
                                    "file_date": file_date.isoformat(),
                                    "trusted_iran_date": iran_now.date().isoformat(),
                                    "remote_git_blob_sha": remote_sha,
                                    "action": "preserve exact original in GitHub quarantine and remove only this verified future-dated path from active data",
                                }
                                self._schedule_remote_quarantine(
                                    name, current, remote_sha, "remote_future_filename_date",
                                    details=details, delete_active=True,
                                )
                                self.logger.warning(
                                    "Future-dated GitHub data file scheduled for lossless quarantine • %s • file_date=%s trusted_date=%s",
                                    name, file_date.isoformat(), iran_now.date().isoformat(),
                                    extra={"category": "AUDIT"},
                                )
                                # Do not try the same future-dated manifest blob
                                # as a recovery candidate. It is not valid for
                                # today's active history and must not be renamed.
                                return None
                        except (ValueError, OSError) as quarantine_error:
                            self.logger.error(
                                "Could not quarantine future-dated repository file %s: %s",
                                name, quarantine_error, extra={"category": "SYNC"},
                            )
                    # A corrupt remote JSON/status or irrecoverable CSV must not
                    # discard an independently validated local copy.
                    if local_raw is not None:
                        try:
                            self._validate_managed_file(name, local_raw)
                            self._schedule_remote_quarantine(
                                name, current, remote_sha,
                                "remote_invalid_sensor_csv" if is_sensor_csv_name(name) else "remote_invalid_managed_json",
                                details={
                                    "validation_error": str(validation_error)[:240],
                                    "action": "preserve exact invalid remote bytes and replace active path with independently verified local bytes",
                                },
                                delete_active=False,
                            )
                            self.logger.warning("A repository data file failed validation; preserved remote original and kept verified local copy", extra={"category": "SYNC"})
                            return local_raw
                        except ValueError:
                            pass
                    backup = self._expected_backup(expected)
                    if backup is not None:
                        try:
                            self._validate_managed_file(name, backup)
                            self._schedule_remote_quarantine(
                                name, current, remote_sha,
                                "remote_invalid_sensor_csv" if is_sensor_csv_name(name) else "remote_invalid_managed_json",
                                details={
                                    "validation_error": str(validation_error)[:240],
                                    "action": "preserve exact invalid remote bytes and restore independently verified manifest baseline",
                                },
                                delete_active=False,
                            )
                            self.logger.debug("Remote %s failed validation; preserved original and recovered its last verified revision", name)
                            return backup
                        except ValueError:
                            salvaged_backup = self._salvage_current_day_remote_csv(name, backup, validation_error)
                            if salvaged_backup is not None:
                                self._schedule_remote_quarantine(
                                    name, current, remote_sha,
                                    "remote_invalid_sensor_csv" if is_sensor_csv_name(name) else "remote_invalid_managed_json",
                                    details={
                                        "validation_error": str(validation_error)[:240],
                                        "action": "preserve invalid remote original and replace it with rows salvaged from the manifest backup",
                                    },
                                    delete_active=False,
                                )
                                return salvaged_backup
                    if is_sensor_csv_name(name):
                        # A sensor CSV with no valid local or manifest baseline
                        # must not poison every future reconciliation. Preserve
                        # its exact bytes first; only the SHA-verified bad path
                        # will be removed from active history in the same commit.
                        try:
                            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                            iran_now = self._now_utc().astimezone(iran_tz)
                            details = {
                                "validation_error": str(validation_error)[:240],
                                "trusted_iran_date": iran_now.date().isoformat(),
                                "remote_git_blob_sha": remote_sha,
                                "action": "no verified local or manifest backup existed; preserve exact bytes in quarantine and remove only this invalid sensor path from active history",
                            }
                            self._schedule_remote_quarantine(
                                name, current, remote_sha, "remote_invalid_sensor_csv",
                                details=details, delete_active=True,
                            )
                            self.logger.warning(
                                "Unrecoverable remote sensor CSV preserved and scheduled for SHA-guarded quarantine • %s • %s",
                                name, str(validation_error)[:180], extra={"category": "AUDIT"},
                            )
                            return None
                        except (OSError, ValueError, GitHubSyncError) as quarantine_error:
                            self.logger.error(
                                "Could not quarantine invalid repository sensor file %s: %s",
                                name, quarantine_error, extra={"category": "SYNC"},
                            )
                    self.logger.error(
                        "Repository data validation failed for %s; no verified backup is available • %s",
                        name, str(validation_error)[:220], extra={"category": "SYNC"},
                    )
                    return None

            # Union a changed remote copy with its immutable baseline when that
            # baseline is valid. An invalid baseline must not discard the
            # independently validated current file.
            if expected_git_sha and not remote_matches_manifest:
                backup = self._expected_backup(expected)
                if backup is not None:
                    try:
                        self._validate_managed_file(name, backup)
                        if name.endswith(".csv"):
                            current, _ = merge_sensor_csv(current, backup)
                        else:
                            current = self._merge_json_data(name, current, backup)
                        self._baseline_reconciled = getattr(self, "_baseline_reconciled", 0) + 1
                        self.logger.debug("Merged %s with its last verified manifest revision", name)
                    except ValueError:
                        self.logger.warning(
                            "The manifest baseline for %s is also invalid; retaining only the separately validated current copy",
                            name, extra={"category": "SYNC"},
                        )
            return current

        # A file referenced by the last valid manifest may have been deleted
        # from the current tree. Git still retains its blob while it is reachable
        # from repository history, so recover it by its recorded object SHA.
        backup = self._expected_backup(expected)
        if backup is not None:
            try:
                self._validate_managed_file(name, backup)
                self.logger.info("Recovered missing remote history file %s from its verified manifest backup", name)
                return backup
            except ValueError as validation_error:
                salvaged = self._salvage_current_day_remote_csv(name, backup, validation_error)
                if salvaged is not None:
                    return salvaged
                return None
        return None

    def _history_audit_verified(
        self,
        changed_files: list[str],
        required_files: list[str],
        invalid_files: dict[str, str],
        missing_required_files: list[str],
    ) -> bool:
        """Whether every historical sensor file was checked and matched.

        Current-day CSVs and the two public JSON snapshots are volatile by
        design. They are published by the five-minute worker and must not keep
        forcing a complete historical scan when only those paths changed.
        """
        volatile = set(required_files) | JSON_DATA_NAMES
        historical_changes = [
            name for name in changed_files
            if name not in volatile and is_sensor_csv_name(name)
        ]
        return (
            not historical_changes
            and not invalid_files
            and not missing_required_files
            and not self._pending_remote_quarantine
        )

    def _merge(self, name: str, local_raw: bytes | None, remote_raw: bytes | None) -> bytes | None:
        """Merge two copies using this engine's trusted-clock-aware JSON rules.

        This must remain an instance method: JSON merges require the engine's
        trusted clock via ``_merge_json_data``. A staticmethod here caused
        ``NameError: self is not defined`` whenever status/outage JSON differed,
        aborting both active-day and full-history reconciliation.
        """
        if local_raw is not None and remote_raw is not None:
            if hashlib.sha256(local_raw).digest() == hashlib.sha256(remote_raw).digest():
                return local_raw
            if name.endswith(".csv"):
                merged, _ = merge_sensor_csv(local_raw, remote_raw)
                return merged
            return self._merge_json_data(name, local_raw, remote_raw)
        if local_raw is not None:
            return local_raw
        return remote_raw

    def _commit_changes(
        self,
        head_sha: str,
        base_tree_sha: str,
        remote_tree: dict[str, dict[str, Any]],
        files: dict[str, bytes],
        manifest_raw: bytes,
    ) -> str | None:
        desired = dict(files)
        desired[MANIFEST_NAME] = manifest_raw
        self._last_commit_paths = []
        self._last_quarantined_remote_files = []

        # Reconcile the existing data subtree. Deletion is prohibited by
        # default; the only deletions allowed are explicit, independently
        # verified invalid sensor files whose exact bytes are copied into a
        # content-addressed quarantine path in this same atomic commit. A good
        # local/manifest fallback replaces the active path; an unrecoverable or
        # future-dated file is removed from active history.
        root_tree = self._request("GET", f"git/trees/{base_tree_sha}").json()
        data_entry = next((item for item in root_tree.get("tree", []) if item.get("path") == "data" and item.get("type") == "tree"), None)
        data_tree_sha = str(data_entry.get("sha")) if data_entry and data_entry.get("sha") else None
        changed: list[dict[str, Any]] = []

        for name, raw in sorted(desired.items()):
            desired_sha = git_blob_sha(raw)
            current_item = remote_tree.get(name)
            if current_item and current_item.get("sha") == desired_sha:
                continue
            blob = self._request("POST", "git/blobs", {
                "content": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
            }).json()
            blob_sha = blob.get("sha")
            if not blob_sha:
                raise GitHubSyncError(f"GitHub did not return a blob SHA for {name}")
            changed.append({"path": name, "mode": "100644", "type": "blob", "sha": blob_sha})

        # Preserve the remote originals even when they are not valid for the
        # active data timeline. Never delete a path unless its blob SHA still
        # matches the exact revision inspected during this reconciliation.
        for name, record in sorted(self._pending_remote_quarantine.items()):
            current_item = remote_tree.get(name)
            expected_remote_sha = str(record.get("remote_sha") or "")
            if not current_item or current_item.get("sha") != expected_remote_sha:
                self.logger.warning(
                    "Skipped quarantine deletion because the remote file changed during reconciliation • %s",
                    name, extra={"category": "SYNC"},
                )
                continue
            raw = record.get("raw")
            if not isinstance(raw, bytes) or git_blob_sha(raw) != expected_remote_sha:
                raise GitHubSyncError(f"Quarantine source bytes do not match the inspected remote revision: {name}")

            digest = hashlib.sha256(raw).hexdigest()
            quarantine_reason = str(record.get("reason") or "remote_future_filename_date")
            safe_bucket = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in quarantine_reason)[:64] or "remote_invalid_data"
            quarantine_base = f"_quarantine/{safe_bucket}/{name}.{digest[:16]}.original"
            metadata = {
                "source_file": name,
                "reason": quarantine_reason,
                "sha256": digest,
                "git_blob_sha": expected_remote_sha,
                "size_bytes": len(raw),
                "quarantined_at": self._iso_now(),
                "details": record.get("details") or {},
                "recovery": "Exact remote bytes preserved. Review the metadata before manual restoration; never invent or retimestamp sensor data.",
            }
            metadata_raw = (json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            for quarantine_name, quarantine_raw in (
                (quarantine_base, raw),
                (quarantine_base + ".json", metadata_raw),
            ):
                desired_q_sha = git_blob_sha(quarantine_raw)
                existing_q = remote_tree.get(quarantine_name)
                if existing_q and existing_q.get("sha") == desired_q_sha:
                    continue
                blob = self._request("POST", "git/blobs", {
                    "content": base64.b64encode(quarantine_raw).decode("ascii"),
                    "encoding": "base64",
                }).json()
                blob_sha = blob.get("sha")
                if not blob_sha:
                    raise GitHubSyncError(f"GitHub did not return a quarantine blob SHA for {quarantine_name}")
                changed.append({"path": quarantine_name, "mode": "100644", "type": "blob", "sha": blob_sha})

            # Replace a corrupt remote file when verified local/manifest bytes
            # are part of desired; remove the active path only when no verified
            # backup exists or the filename itself is future-dated.
            if record.get("delete_active", True):
                # Git Trees API treats an explicit null SHA as a deletion. It is
                # safe here because the exact old SHA was checked immediately above.
                changed.append({"path": name, "mode": "100644", "type": "blob", "sha": None})
            self._last_quarantined_remote_files.append(name)

        if not changed:
            return None

        self._last_commit_paths = [item["path"] for item in changed]
        subtree_payload: dict[str, Any] = {"tree": changed}
        if data_tree_sha:
            subtree_payload["base_tree"] = data_tree_sha
        new_data_tree_sha = self._request("POST", "git/trees", subtree_payload).json().get("sha")
        if not new_data_tree_sha:
            raise GitHubSyncError("GitHub did not return the reconciled data subtree SHA")
        new_root_tree_sha = self._request("POST", "git/trees", {
            "base_tree": base_tree_sha,
            "tree": [{"path": "data", "mode": "040000", "type": "tree", "sha": new_data_tree_sha}],
        }).json().get("sha")
        if not new_root_tree_sha:
            raise GitHubSyncError("GitHub did not return the reconciled root tree SHA")
        commit_sha = self._request("POST", "git/commits", {
            "message": (
                "data: quarantine invalid remote sensor files and reconcile history"
                if self._last_quarantined_remote_files else "data: full-history reconciliation"
            ),
            "tree": new_root_tree_sha,
            "parents": [head_sha],
        }).json().get("sha")
        if not commit_sha:
            raise GitHubSyncError("GitHub did not return the reconciliation commit SHA")
        self._request("PATCH", f"git/refs/heads/{quote(self.branch, safe='')}", {
            "sha": commit_sha,
            "force": False,
        })
        if self._last_quarantined_remote_files:
            self.logger.warning(
                "Invalid remote sensor files quarantined without loss • files=%s • active paths repaired/removed=%s",
                len(self._last_quarantined_remote_files),
                ", ".join(self._last_quarantined_remote_files),
                extra={"category": "AUDIT"},
            )
        return str(commit_sha)

    def _token_fingerprint(self) -> str | None:
        if not self.token:
            return None
        # A short one-way fingerprint detects credential rotation without
        # persisting or exposing the credential itself.
        return hashlib.sha256(self.token.encode("utf-8")).hexdigest()[:16]

    def _load_state(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "last_attempt_at": None,
            "last_success_at": None,
            "last_error": None,
            "last_error_kind": None,
            "consecutive_failures": 0,
            "uploaded": 0,
            "downloaded": 0,
            "merged": 0,
            "recovered": 0,
            "remote_files": 0,
            "remote_quarantine_files": 0,
            "local_files": 0,
            "pending_local": None,
            "pending_known": False,
            "last_commit": None,
            "auth_required": False,
            "auth_error_kind": None,
            "auth_http_status": None,
            "auth_token_fingerprint": None,
            "last_full_audit_at": None,
            "last_full_audit_files": 0,
            "last_full_audit_error": None,
        }
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                defaults.update(value)
        except (OSError, json.JSONDecodeError, TypeError):
            pass

        # Old releases could persist future last-success/audit markers after a
        # host-clock jump. Never let a future marker suppress retries or force
        # an endless weekly-audit loop. Clear only the invalid marker; preserve
        # all sensor CSVs, manifests and genuine past success records.
        try:
            now = self._now_utc()
            future_fields = []
            for key in (
                "last_attempt_at", "last_success_at", "last_full_audit_at",
                "last_complete_sync_at", "last_snapshot_published_at",
            ):
                raw_stamp = defaults.get(key)
                if not isinstance(raw_stamp, str) or not raw_stamp.strip():
                    continue
                try:
                    stamp = dt.datetime.fromisoformat(raw_stamp.replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=dt.timezone.utc)
                    if stamp.astimezone(dt.timezone.utc) > now + dt.timedelta(minutes=2):
                        defaults[key] = None
                        future_fields.append(key)
                except ValueError:
                    defaults[key] = None
                    future_fields.append(key)
            if future_fields:
                defaults["recovered_future_markers"] = sorted(set(
                    list(defaults.get("recovered_future_markers") or []) + future_fields
                ))
                defaults["state_recovery_required"] = True
        except GitHubSyncError:
            # Keep the existing state read-only until trusted time returns.
            pass
        return defaults

    def _save_state(self, value: dict[str, Any]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_name(
                f".{self.state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            with self.io_lock:
                current: dict[str, Any] = {}
                try:
                    loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        current = loaded
                except (OSError, json.JSONDecodeError, TypeError):
                    pass

                merged = {**current, **value}
                # Sync and the independent 7-day auditor may finish close
                # together. Preserve whichever operation has the newer marker
                # so a stale in-memory snapshot cannot erase the other result.
                groups = (
                    (("last_attempt_at", "last_success_at"), (
                        "last_attempt_at", "last_success_at", "last_error", "last_error_kind",
                        "auth_required", "auth_error_kind", "auth_http_status", "auth_token_fingerprint",
                        "consecutive_failures", "uploaded", "downloaded", "merged", "recovered",
                        "baseline_reconciled", "remote_files", "local_files", "pending_local",
                        "pending_known", "last_commit",
                    )),
                    (("last_full_audit_at",), (
                        "last_full_audit_at", "last_full_audit_files", "last_full_audit_error",
                        "last_full_audit_invalid_files", "last_full_audit_duration_seconds",
                    )),
                )
                for markers, keys in groups:
                    current_marker = max((str(current.get(key) or "") for key in markers), default="")
                    incoming_marker = max((str(value.get(key) or "") for key in markers), default="")
                    if current_marker and current_marker > incoming_marker:
                        for key in keys:
                            if key in current:
                                merged[key] = current[key]

                with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                    handle.write(json.dumps(merged, ensure_ascii=False, indent=2))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.state_path)
        except OSError as exc:
            self.logger.warning("Sync status could not be saved locally", extra={"category": "SYNC"})

    def status(self) -> dict[str, Any]:
        return self._load_state()

    def audit_local_store(self) -> dict[str, Any]:
        """Validate every managed local data file without depending on GitHub."""
        state = self._load_state()
        started = time.monotonic()
        invalid: dict[str, str] = {}
        try:
            files, invalid = self._read_local_files(force_validate=True)

            # The manifest is part of the local integrity boundary too. It is
            # deliberately checked separately because it is not a sensor file.
            manifest_path = self.data_dir / MANIFEST_NAME
            cached_manifest = self._load_local_manifest()
            if manifest_path.exists() and not cached_manifest:
                invalid[MANIFEST_NAME] = "manifest is unreadable or has an unsupported schema"

            expected_files = cached_manifest.get("files", {}) if isinstance(cached_manifest, dict) else {}
            for name in expected_files if isinstance(expected_files, dict) else ():
                if self._managed_name(name) and not (self.data_dir / name).is_file():
                    invalid[name] = "file is listed in the manifest but missing locally"

            completed_at = self._iso_now()
            checked = len(files) + len(invalid)
            error_summary = (
                f"{len(invalid)} integrity issue(s): " + ", ".join(sorted(invalid)[:8])
                if invalid else None
            )
            state.update({
                "last_full_audit_at": completed_at,
                "last_full_audit_files": checked,
                "last_full_audit_error": error_summary,
                "last_full_audit_invalid_files": sorted(invalid)[:100],
                "last_full_audit_duration_seconds": round(time.monotonic() - started, 2),
            })
            self._save_state(state)
            result = {
                "ok": not invalid,
                "files_checked": checked,
                "valid_files": len(files),
                "invalid_files": invalid,
                "last_full_audit_at": completed_at,
                "duration_seconds": round(time.monotonic() - started, 2),
            }
            if invalid:
                self.logger.warning(
                    "7-day local data integrity audit completed with %s issue(s) across %s files",
                    len(invalid), checked,
                )
            else:
                self.logger.info(
                    "7-day local data integrity audit passed • files=%s • duration=%.2fs",
                    checked, result["duration_seconds"],
                )
            return result
        except Exception as exc:
            completed_at = self._iso_now()
            state.update({
                "last_full_audit_at": completed_at,
                "last_full_audit_files": len(invalid),
                "last_full_audit_error": str(exc),
                "last_full_audit_invalid_files": sorted(invalid)[:100],
                "last_full_audit_duration_seconds": round(time.monotonic() - started, 2),
            })
            self._save_state(state)
            self.logger.error("Weekly local data integrity audit failed; see the health panel", extra={"category": "AUDIT"})
            return {
                "ok": False,
                "files_checked": len(invalid),
                "valid_files": 0,
                "invalid_files": invalid,
                "error": str(exc),
                "last_full_audit_at": completed_at,
                "duration_seconds": round(time.monotonic() - started, 2),
            }

    def _quarantine_bytes(
        self,
        name: str,
        raw: bytes,
        reason: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> Path:
        """Preserve suspect bytes before any repair; quarantine is never synced."""
        digest = hashlib.sha256(raw).hexdigest()
        safe_name = Path(name).name.replace("..", "_")
        bucket = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in reason)[:64] or "unknown"
        directory = self.data_dir / "_quarantine" / bucket
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"{safe_name}.{digest[:16]}.original"
        if not destination.exists():
            temporary = destination.with_name(destination.name + f".{os.getpid()}.tmp")
            with temporary.open("wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        metadata_path = destination.with_suffix(destination.suffix + ".json")
        if not metadata_path.exists():
            metadata = {
                "source_file": safe_name,
                "reason": reason,
                "sha256": digest,
                "size_bytes": len(raw),
                "quarantined_at": self._iso_now(),
                "details": details or {},
                "recovery": "Original bytes are preserved. Review before manual restore; do not rename a future-dated file automatically.",
            }
            temporary_meta = metadata_path.with_name(metadata_path.name + f".{os.getpid()}.tmp")
            temporary_meta.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary_meta, metadata_path)
        return destination

    @staticmethod
    def _salvage_sensor_rows(raw: bytes) -> list[dict[str, Any]]:
        """Best-effort row salvage; never substitutes guessed or fabricated values."""
        try:
            text = raw.decode("utf-8-sig", errors="strict")
            reader = csv.reader(io.StringIO(text, newline=""))
            headers_raw = next(reader, None) or []
            headers = [str(x or "").replace("\x00", "").strip().lower() for x in headers_raw]
            indexes = {key: headers.index(key) for key in ("time", "temperature", "humidity") if key in headers}
            if len(indexes) != 3:
                return []
            rows: list[dict[str, Any]] = []
            for row in reader:
                try:
                    clock = str(row[indexes["time"]]).replace("\x00", "").strip()
                    dt.datetime.strptime(clock, "%H:%M:%S")
                    temperature = float(str(row[indexes["temperature"]]).replace("\x00", "").strip())
                    humidity = float(str(row[indexes["humidity"]]).replace("\x00", "").strip())
                    if not (-40 <= temperature <= 100 and 0 <= humidity <= 100):
                        continue
                    if not (float("-inf") < temperature < float("inf") and float("-inf") < humidity < float("inf")):
                        continue
                    rows.append({"time": clock, "temperature": round(temperature, 2), "humidity": round(humidity, 2)})
                except (IndexError, ValueError, TypeError):
                    continue
            return rows
        except (UnicodeDecodeError, csv.Error):
            return []

    def repair_local_store(self) -> dict[str, Any]:
        """Immediately repair safely salvageable CSVs and quarantine originals.

        This is deliberately separate from the seven-day scheduler. All original
        bytes are retained under data/_quarantine before an edit or move. Files
        with future filename dates are never silently retimestamped.
        """
        started = time.monotonic()
        now_utc = self._now_utc()
        iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
        iran_now = now_utc.astimezone(iran_tz)
        today = iran_now.date()
        tolerance = dt.timedelta(seconds=120)
        report: dict[str, Any] = {
            "ok": True, "scanned": 0, "repaired": 0, "quarantined": 0,
            "future_files": 0, "future_rows": 0, "unrecoverable": [],
            "conflicting_files": 0, "conflicting_timestamps": 0, "conflicting_rows": 0,
            "quarantine_dir": str(self.data_dir / "_quarantine"),
        }
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.io_lock:
            paths = [p for p in self.data_dir.iterdir() if p.is_file() and is_sensor_csv_name(p.name)]
        for path in sorted(paths):
            try:
                with self.io_lock:
                    if not path.is_file():
                        continue
                    original = path.read_bytes()
                report["scanned"] += 1
                file_date = dt.date.fromisoformat(path.stem.rsplit("_", 1)[-1])
                if file_date > today:
                    self._quarantine_bytes(path.name, original, "future_filename_date", details={"file_date": file_date.isoformat(), "trusted_iran_date": today.isoformat()})
                    with self.io_lock:
                        if path.is_file() and hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(original).digest():
                            path.unlink()
                    report["quarantined"] += 1
                    report["future_files"] += 1
                    self.logger.warning("Future-dated sensor file quarantined without data loss • %s", path.name, extra={"category": "AUDIT"})
                    continue

                salvaged = False
                try:
                    rows = parse_sensor_csv(original)
                except ValueError as exc:
                    self._quarantine_bytes(path.name, original, "malformed_csv", details={"validation_error": str(exc)})
                    rows = self._salvage_sensor_rows(original)
                    salvaged = True
                    report["quarantined"] += 1

                if not rows:
                    # No value can be reconstructed safely. Move the file only
                    # after a byte-identical quarantine copy has been persisted.
                    self._quarantine_bytes(path.name, original, "unrecoverable_csv", details={"action": "original moved out of active data namespace"})
                    with self.io_lock:
                        if path.is_file() and path.read_bytes() == original:
                            path.unlink()
                    report["unrecoverable"].append(path.name)
                    report["quarantined"] += 1
                    continue

                future_rows = []
                if file_date == today:
                    future_rows = [r for r in rows if dt.datetime.combine(today, dt.time.fromisoformat(r["time"]), tzinfo=iran_tz) > iran_now + tolerance]
                    if future_rows:
                        self._quarantine_bytes(path.name, original, "future_sample_rows", details={"excluded_rows": len(future_rows), "trusted_now_iran": iran_now.isoformat()})
                        report["future_rows"] += len(future_rows)
                        report["quarantined"] += 1
                    rows = [r for r in rows if r not in future_rows]

                if not rows:
                    with self.io_lock:
                        if path.is_file() and path.read_bytes() == original:
                            path.unlink()
                    report["unrecoverable"].append(path.name)
                    continue

                # Ambiguous same-second readings are deliberately measured only
                # after current-day future rows have been excluded. They remain
                # in the CSV; the dashboard warns instead of guessing a winner.
                collision = summarize_timestamp_conflicts(rows)
                if collision["conflicting_timestamps"]:
                    report["conflicting_files"] += 1
                    report["conflicting_timestamps"] += collision["conflicting_timestamps"]
                    report["conflicting_rows"] += collision["conflicting_rows"]

                repaired = serialize_sensor_rows(rows)
                # A valid historical file is immutable even if canonical CSV
                # formatting would differ (e.g. 25.0 vs 25.00). Rewrite only
                # after a genuine row-level salvage or future-tail quarantine.
                needs_write = salvaged or bool(future_rows)
                if needs_write:
                    # Preserve the pre-repair bytes first (above), then ensure
                    # the file hasn't received new sensor rows since our read.
                    with self.io_lock:
                        current = path.read_bytes() if path.is_file() else None
                        if current != original:
                            # Concurrent poll appended new data. Re-read/validate
                            # it instead of overwriting with a stale snapshot.
                            try:
                                current_rows = parse_sensor_csv(current or b"")
                                if file_date == today:
                                    current_rows = [r for r in current_rows if dt.datetime.combine(today, dt.time.fromisoformat(r["time"]), tzinfo=iran_tz) <= iran_now + tolerance]
                                repaired = serialize_sensor_rows(current_rows)
                            except ValueError:
                                report["unrecoverable"].append(path.name)
                                continue
                        temporary = path.with_name(f".{path.name}.{os.getpid()}.repair.tmp")
                        with temporary.open("wb") as handle:
                            handle.write(repaired)
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(temporary, path)
                    self._validate_managed_file(path.name, repaired)
                    report["repaired"] += 1
                    self.logger.warning("Sensor CSV repaired from verified rows; original preserved in quarantine • %s", path.name, extra={"category": "AUDIT"})
            except Exception as exc:
                report["ok"] = False
                report["unrecoverable"].append(path.name)
                self.logger.error("Automatic data recovery skipped %s • %s", path.name, str(exc)[:180], extra={"category": "AUDIT"})
        report["duration_seconds"] = round(time.monotonic() - started, 2)
        report["quarantine_dir"] = str(self.data_dir / "_quarantine")
        return report

    def _read_local_scope(self, names: set[str]) -> tuple[dict[str, bytes], dict[str, str], dict[str, Any]]:
        """Read and validate only explicitly named files; never enumerate data/."""
        files: dict[str, bytes] = {}
        invalid: dict[str, str] = {}
        with self.io_lock:
            cached_manifest = self._load_local_manifest()
            for name in sorted(names):
                if not self._managed_name(name):
                    continue
                path = self.data_dir / name
                try:
                    if path.is_file():
                        files[name] = path.read_bytes()
                except OSError as exc:
                    invalid[name] = str(exc)
        cached_entries = cached_manifest.get("files", {}) if isinstance(cached_manifest, dict) else {}
        for name, raw in list(files.items()):
            cached = cached_entries.get(name) if isinstance(cached_entries, dict) else None
            cached_hash = cached.get("sha256") if isinstance(cached, dict) else None
            cached_size = cached.get("size_bytes") if isinstance(cached, dict) else None
            digest = hashlib.sha256(raw).hexdigest()
            is_current_day = False
            if is_sensor_csv_name(name):
                iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                is_current_day = self._validate_sensor_filename_date(name) == self._now_utc().astimezone(iran_tz).date()
            trusted = (
                not is_current_day
                and isinstance(cached_hash, str)
                and digest == cached_hash
                and (cached_size is None or cached_size == len(raw))
                and b"\x00" not in raw
            )
            if not trusted:
                try:
                    self._validate_managed_file(name, raw)
                except ValueError as exc:
                    files.pop(name, None)
                    recovered_raw: bytes | None = None
                    # Attempt row-level recovery before isolating the file. The
                    # full original is quarantined first, and only rows that pass
                    # numeric/range/time checks are eligible for restoration.
                    if is_sensor_csv_name(name) and len(raw) <= 5 * 1024 * 1024:
                        try:
                            salvage_rows = self._salvage_sensor_rows(raw)
                            file_date = dt.date.fromisoformat(name.rsplit("_", 1)[1][:-4])
                            iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
                            iran_now = self._now_utc().astimezone(iran_tz)
                            if file_date == iran_now.date():
                                cutoff = iran_now + dt.timedelta(seconds=120)
                                salvage_rows = [
                                    row for row in salvage_rows
                                    if dt.datetime.combine(file_date, dt.time.fromisoformat(row["time"]), tzinfo=iran_tz) <= cutoff
                                ]
                            if salvage_rows:
                                self._quarantine_bytes(name, raw, "sync_salvage_original", details={"validation_error": str(exc), "salvaged_rows": len(salvage_rows)})
                                recovered_raw = serialize_sensor_rows(salvage_rows)
                                self._validate_managed_file(name, recovered_raw)
                                if self._write_local_file(name, recovered_raw):
                                    files[name] = recovered_raw
                                    invalid.pop(name, None)
                                    self.logger.warning("Automatically salvaged valid rows from a damaged sensor file; original preserved • %s", name, extra={"category": "AUDIT"})
                                    continue
                        except (ValueError, OSError):
                            recovered_raw = None
                    invalid[name] = str(exc)
                    try:
                        if name.endswith(".csv"):
                            self._quarantine_bytes(name, raw, "invalid_local_csv", details={"validation_error": str(exc)})
                            with self.io_lock:
                                current_path = self.data_dir / name
                                if current_path.is_file() and current_path.read_bytes() == raw:
                                    current_path.unlink()
                    except OSError:
                        pass
        return files, invalid, cached_manifest

    def _get_branch_data_tree_shallow(self) -> tuple[str, str, str | None]:
        """Read only the repository root tree; do not recursively enumerate data/ history."""
        ref = self._request("GET", f"git/ref/heads/{quote(self.branch, safe='')}").json()
        head_sha = ref.get("object", {}).get("sha")
        if not head_sha:
            raise GitHubSyncError("GitHub did not return the configured branch head")
        commit = self._request("GET", f"git/commits/{head_sha}").json()
        root_tree_sha = commit.get("tree", {}).get("sha")
        if not root_tree_sha:
            raise GitHubSyncError("GitHub did not return the current root tree")
        root_tree = self._request("GET", f"git/trees/{root_tree_sha}").json()
        if root_tree.get("truncated"):
            raise GitHubSyncError("GitHub returned a truncated repository root tree")
        data_entry = next((item for item in root_tree.get("tree", []) if item.get("path") == "data" and item.get("type") == "tree"), None)
        return head_sha, root_tree_sha, (str(data_entry.get("sha")) if data_entry and data_entry.get("sha") else None)

    def _get_remote_scoped_file(self, name: str) -> tuple[dict[str, Any] | None, bytes | None]:
        """Fetch one named data file through Contents API; no historic directory scan."""
        endpoint = f"contents/data/{quote(name, safe='')}?ref={quote(self.branch, safe='')}"
        response = self._request("GET", endpoint, accepted=(200, 404))
        if response.status_code == 404:
            return None, None
        payload = response.json()
        sha = payload.get("sha")
        if not isinstance(sha, str) or not sha:
            raise GitHubSyncError(f"GitHub did not return a blob SHA for data/{name}")
        raw = self._get_blob(sha)
        return {"sha": sha, "path": f"data/{name}"}, raw

    def _commit_scoped_changes(
        self,
        head_sha: str,
        root_tree_sha: str,
        data_tree_sha: str | None,
        remote_scope: dict[str, dict[str, Any]],
        desired_files: dict[str, bytes],
        manifest_raw: bytes,
    ) -> str | None:
        """Commit only selected daily files + the manifest, preserving all other tree entries."""
        desired = dict(desired_files)
        if manifest_raw is not None:
            desired[MANIFEST_NAME] = manifest_raw
        updates: list[dict[str, str]] = []
        self._last_commit_paths = []
        for name, raw in sorted(desired.items()):
            current = remote_scope.get(name)
            if current and current.get("sha") == git_blob_sha(raw):
                continue
            blob = self._request("POST", "git/blobs", {
                "content": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
            }).json()
            blob_sha = blob.get("sha")
            if not blob_sha:
                raise GitHubSyncError(f"GitHub did not return a blob SHA for {name}")
            updates.append({"path": name, "mode": "100644", "type": "blob", "sha": blob_sha})

        if not updates:
            return None

        self._last_commit_paths = [item["path"] for item in updates]
        subtree_payload: dict[str, Any] = {"tree": updates}
        if data_tree_sha:
            subtree_payload["base_tree"] = data_tree_sha
        new_data_tree = self._request("POST", "git/trees", subtree_payload).json().get("sha")
        if not new_data_tree:
            raise GitHubSyncError("GitHub did not return the updated data tree SHA")

        new_root_tree = self._request("POST", "git/trees", {
            "base_tree": root_tree_sha,
            "tree": [{"path": "data", "mode": "040000", "type": "tree", "sha": new_data_tree}],
        }).json().get("sha")
        if not new_root_tree:
            raise GitHubSyncError("GitHub did not return the updated repository root tree SHA")

        commit_sha = self._request("POST", "git/commits", {
            "message": "data: publish active-day sensor snapshot",
            "tree": new_root_tree,
            "parents": [head_sha],
        }).json().get("sha")
        if not commit_sha:
            raise GitHubSyncError("GitHub did not return the active-day commit SHA")
        self._request("PATCH", f"git/refs/heads/{quote(self.branch, safe='')}", {
            "sha": commit_sha,
            "force": False,
        })
        return str(commit_sha)

    def _sync_active_day_once(self, required_names: list[str]) -> dict[str, Any]:
        """Fast publication path: touch today's CSVs + status + manifest only."""
        self._last_commit_paths = []
        started = time.monotonic()
        state = self._load_state()
        fingerprint = self._token_fingerprint()
        counts = {"uploaded": 0, "downloaded": 0, "merged": 0, "recovered": 0, "baseline_reconciled": 0}

        if state.get("auth_required") and state.get("auth_token_fingerprint") == fingerprint and fingerprint:
            return {"ok": False, "error": state.get("last_error") or "GitHub credentials must be updated", "auth_required": True, "error_kind": state.get("auth_error_kind") or "authentication", "state": state, **counts}
        if state.get("auth_required"):
            state.update({"auth_required": False, "auth_error_kind": None, "auth_http_status": None, "auth_token_fingerprint": None})

        state["last_attempt_at"] = self._iso_now()
        state["last_error"] = None
        state["last_error_kind"] = None
        try:
            if not self.token:
                raise GitHubSyncError("GitHub token is not configured")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            # This is the complete allowed file scope for every ordinary 5-minute run.
            scope_names = set(required_names)
            scope_names.add("status.json")
            local_files, invalid_local, local_manifest = self._read_local_scope(scope_names)
            for bad_name, reason in invalid_local.items():
                try:
                    bad_path = self.data_dir / bad_name
                    if bad_path.is_file():
                        bad_raw = bad_path.read_bytes()
                        self._quarantine_bytes(bad_name, bad_raw, "sync_validation_failure", details={"validation_error": reason})
                except OSError:
                    pass
                self.logger.warning("A local sensor file needs recovery; checking its verified GitHub copy", extra={"category": "SYNC"})

            remote_manifest_meta, remote_manifest_raw = self._get_remote_scoped_file(MANIFEST_NAME)
            remote_manifest: dict[str, Any] = {}
            remote_manifest_invalid = False
            if remote_manifest_raw:
                try:
                    parsed = json.loads(remote_manifest_raw.decode("utf-8-sig"))
                    if isinstance(parsed, dict) and parsed.get("schema_version") == 1 and isinstance(parsed.get("files"), dict):
                        remote_manifest = parsed
                    else:
                        raise ValueError("unsupported manifest schema")
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    remote_manifest_invalid = True
                    self.logger.warning("Repository manifest is invalid; checking the verified local baseline", extra={"category": "SYNC"})
            remote_entries = remote_manifest.get("files", {}) if isinstance(remote_manifest.get("files"), dict) else {}
            local_entries = local_manifest.get("files", {}) if isinstance(local_manifest.get("files"), dict) else {}
            # Preserve the complete last-known index as one opaque mapping. The
            # five-minute path must not loop over manifest entries or infer the
            # state of historical CSVs; only today's entries are recalculated.
            # Prefer the remote manifest. Use the local copy only as a whole-file
            # fallback when the remote index is absent/invalid.
            preserved_entries = dict(remote_entries) if remote_entries else dict(local_entries)

            head_sha, root_tree_sha, data_tree_sha = self._get_branch_data_tree_shallow()
            # A missing/corrupt manifest must never be replaced with a partial
            # one by the five-minute path. Keep the existing file untouched; the
            # weekly full-history action can rebuild it from all historical data.
            manifest_is_safe_to_update = bool(preserved_entries) or data_tree_sha is None
            if data_tree_sha and not manifest_is_safe_to_update:
                self.logger.debug(
                    "Fast sync is preserving the existing manifest; weekly recovery owns index rebuild",
                    extra={"category": "SYNC"},
                )
            if remote_manifest_meta:
                remote_scope_manifest_meta = remote_manifest_meta
            else:
                remote_scope_manifest_meta = None
            self.logger.info(
                "GitHub shallow inventory loaded • root tree only • historical file contents and paths not enumerated",
                extra={"category": "SYNC"},
            )

            remote_scope: dict[str, dict[str, Any]] = {}
            if remote_scope_manifest_meta:
                remote_scope[MANIFEST_NAME] = remote_scope_manifest_meta
            for name in sorted(scope_names):
                meta, _raw = self._get_remote_scoped_file(name)
                if meta:
                    remote_scope[name] = meta

            expected_files = remote_entries if remote_entries else local_entries
            merged_files: dict[str, bytes] = {}
            for name in sorted(scope_names):
                local_raw = local_files.get(name)
                remote_item = remote_scope.get(name)
                remote_raw = self._remote_data_for(name, local_raw, remote_item, expected_files.get(name))
                if remote_raw is not None:
                    try:
                        self._validate_managed_file(name, remote_raw)
                    except ValueError:
                        remote_raw = None
                chosen = self._merge(name, local_raw, remote_raw)
                if chosen is None:
                    if name in required_names:
                        # Keep the dashboard control-plane publishable even if
                        # this day's CSV has no trustworthy local/remote copy.
                        # The original bytes remain in quarantine/Git history.
                        self.logger.error("No verified copy exists for %s; dashboard status will publish without this history file", name, extra={"category": "SYNC"})
                    continue
                self._validate_managed_file(name, chosen)
                merged_files[name] = chosen
                if local_raw is None:
                    counts["downloaded"] += 1
                elif remote_raw is not None and hashlib.sha256(local_raw).digest() != hashlib.sha256(remote_raw).digest():
                    counts["merged"] += 1

            # Repair only named active files / status. _write_local_file re-reads current bytes under the append lock.
            for name, raw in merged_files.items():
                if self._write_local_file(name, raw):
                    counts["recovered"] += int(name not in local_files)

            # Re-read only the selected names to capture sensor samples appended during the cloud request.
            final_local, final_invalid, _ = self._read_local_scope(scope_names)
            missing_required = sorted(set(required_names) - set(final_local))
            if missing_required and "status.json" not in final_local:
                raise GitHubSyncError(
                    "Required current-day sensor file(s) are missing or invalid and no valid status.json snapshot is available: "
                    + ", ".join(missing_required)
                )
            partial_warning = (
                "Dashboard snapshot published, but current-day history is incomplete; preserved originals are in data/_quarantine and recovery will retry: "
                + ", ".join(missing_required)
            ) if missing_required else None
            self._stamp_sync_status(final_local, missing_required, state, partial_warning)
            # Do not keep an invalid/unsupported active-day SHA in the manifest.
            # The Git blob itself is deliberately not deleted and remains in
            # repository history; local original bytes are also quarantined.
            for missing_name in missing_required:
                preserved_entries.pop(missing_name, None)

            # Update only manifest entries for files in today's publication scope. Historical entries are copied verbatim.
            manifest_raw = None
            if manifest_is_safe_to_update:
                for name, raw in final_local.items():
                    one = self._build_manifest({name: raw}, cached_manifest={"files": preserved_entries})
                    preserved_entries[name] = one["files"][name]
                new_manifest = {
                    "schema_version": 1,
                    "generated_at": self._iso_now(),
                    "file_count": len(preserved_entries),
                    "files": dict(sorted(preserved_entries.items())),
                }
                # Keep the manifest timestamp stable if no managed content / entries changed.
                old_entries = remote_manifest.get("files", {}) if isinstance(remote_manifest.get("files"), dict) else {}
                if old_entries == new_manifest["files"] and remote_manifest.get("generated_at"):
                    new_manifest["generated_at"] = remote_manifest["generated_at"]
                manifest_raw = (json.dumps(new_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

            for name, raw in final_local.items():
                remote_meta = remote_scope.get(name)
                if not remote_meta or remote_meta.get("sha") != git_blob_sha(raw):
                    counts["uploaded"] += 1
            self.logger.info(
                "Active-day publication plan ready • target files=%s • historical CSVs inspected=0 • historical manifest entries preserved=%s",
                len(final_local), len(preserved_entries), extra={"category": "SYNC"},
            )

            # Ref conflicts are retried against the latest branch without scanning history.
            commit_sha = self._commit_scoped_changes(head_sha, root_tree_sha, data_tree_sha, remote_scope, final_local, manifest_raw)
            if manifest_raw is not None:
                self._write_manifest_local(manifest_raw)
            self._last_commit_paths = list(self._last_commit_paths)

            verified_required = []
            for name in required_names:
                if name not in final_local:
                    if name not in missing_required:
                        missing_required.append(name)
                    continue
                final_sha = git_blob_sha(final_local[name])
                old_sha = remote_scope.get(name, {}).get("sha")
                if old_sha == final_sha or name in self._last_commit_paths:
                    verified_required.append(name)
            missing_required = sorted(set(missing_required))
            unverified_present = [name for name in required_names if name in final_local and name not in verified_required]
            if unverified_present:
                raise GitHubSyncError("GitHub did not confirm these current-day files after commit: " + ", ".join(unverified_present))
            state.update({
                "last_error": partial_warning, "last_error_kind": "data_recovery" if partial_warning else None, "auth_required": False,
                "auth_error_kind": None, "auth_http_status": None, "auth_token_fingerprint": None,
                "consecutive_failures": 0, **counts,
                "remote_files": len(preserved_entries),
                "local_files_scoped": len(final_local),
                "pending_local": None, "pending_known": True,
                "last_commit": commit_sha or state.get("last_commit"),
                "last_success_at": self._iso_now() if not missing_required else state.get("last_success_at"),
                "last_snapshot_published_at": self._iso_now(),
                "last_complete_sync_at": self._iso_now() if not missing_required else state.get("last_complete_sync_at"),
                "last_data_sync_complete": not bool(missing_required),
                "missing_required_files": missing_required,
                "last_published_paths": list(self._last_commit_paths),
                "last_sync_scope": "active_day",
            })
            self._save_state(state)
            return {
                "ok": True, "committed": bool(commit_sha), "commit_sha": commit_sha or state.get("last_commit"),
                "published_paths": list(self._last_commit_paths), "verified_required_files": verified_required,
                "missing_required_files": missing_required, "partial": bool(missing_required),
                "snapshot_published": True, "error": partial_warning,
                "scope": "active_day", "historical_files_inspected": 0,
                **counts, "state": state, "last_full_audit_at": state.get("last_full_audit_at"),
            }
        except GitHubRefConflict as exc:
            attempts = int(getattr(self, "_active_ref_conflicts", 0))
            if attempts + 1 < self.max_ref_attempts:
                self._active_ref_conflicts = attempts + 1
                self.logger.warning("GitHub main advanced during active-day publish; refreshing head and retrying (%s/%s)", attempts + 2, self.max_ref_attempts, extra={"category": "SYNC"})
                try:
                    return self._sync_active_day_once(required_names)
                finally:
                    self._active_ref_conflicts = attempts
            state["last_error"] = str(exc)
            state["last_error_kind"] = "branch_conflict"
            state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
            self._save_state(state)
            return {"ok": False, "error": "GitHub main kept changing during publication; automatic retry limit reached", "error_kind": "branch_conflict", "state": state, **counts}
        except (GitHubAuthenticationError, GitHubPermissionError) as exc:
            state.update({
                "last_error": str(exc),
                "last_error_kind": "authentication" if isinstance(exc, GitHubAuthenticationError) else "permissions",
                "auth_required": True,
                "auth_error_kind": "authentication" if isinstance(exc, GitHubAuthenticationError) else "permissions",
                "auth_http_status": getattr(exc, "status_code", 403),
                "auth_token_fingerprint": fingerprint,
                "consecutive_failures": int(state.get("consecutive_failures", 0)) + 1,
            })
            self._save_state(state)
            self.logger.error("GitHub sync needs a token or repository-permission update", extra={"category": "SYNC"})
            return {"ok": False, "error": str(exc), "auth_required": True, "error_kind": state["last_error_kind"], "state": state, **counts}
        except Exception as exc:
            state["last_error"] = str(exc)
            state["last_error_kind"] = "sync"
            state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
            self._save_state(state)
            self.logger.error("GitHub active-day sync failed; see the health panel for details", extra={"category": "SYNC"})
            return {"ok": False, "error": str(exc), "state": state, "scope": "active_day", "historical_files_inspected": 0, **counts}

    def sync_once(
        self,
        deep_audit: bool = False,
        required_files: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Ordinary runs are strictly active-day only; full history requires explicit deep_audit."""
        required_names = sorted({
            name for name in (required_files or ())
            if self._managed_name(name) and name.endswith(".csv")
        })
        if deep_audit:
            self.logger.debug(
                "Explicit full-history reconciliation started",
                extra={"category": "AUDIT"},
            )
            return self._sync_full_history_once(deep_audit=True, required_files=required_names)
        self.logger.info(
            "Fast sync scope locked • active-day files=%s + status.json • no historical enumeration",
            len(required_names), extra={"category": "SYNC"},
        )
        return self._sync_active_day_once(required_names)

    def _sync_full_history_once(
        self,
        deep_audit: bool = False,
        required_files: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Run a safe two-way sync and verify any required active-day sensor files."""
        required_names = sorted({name for name in (required_files or ()) if self._managed_name(name) and name.endswith(".csv")})
        self._last_commit_paths = []
        self.logger.info(
            "GitHub sync engine entered • required active-day files=%s • deep_audit=%s",
            len(required_names), deep_audit, extra={"category": "SYNC"},
        )
        state = self._load_state()
        self._baseline_reconciled = 0
        fingerprint = self._token_fingerprint()
        counts = {"uploaded": 0, "downloaded": 0, "merged": 0, "recovered": 0, "baseline_reconciled": 0, "quarantined_remote": 0}

        # A rejected credential is a configuration problem, not a transient
        # outage. Avoid hammering the GitHub API with the same invalid token.
        # Restarting after token rotation changes this fingerprint and
        # automatically re-enables synchronization.
        if state.get("auth_required") and state.get("auth_token_fingerprint") == fingerprint and fingerprint:
            return {
                "ok": False,
                "error": state.get("last_error") or "GitHub credentials must be updated",
                "auth_required": True,
                "error_kind": state.get("auth_error_kind") or "authentication",
                "auth_http_status": state.get("auth_http_status"),
                "state": state,
                "last_full_audit_at": state.get("last_full_audit_at"),
                **counts,
            }
        if state.get("auth_required"):
            state.update({
                "auth_required": False,
                "auth_error_kind": None,
                "auth_http_status": None,
                "auth_token_fingerprint": None,
            })

        state["last_attempt_at"] = self._iso_now()
        state["last_error"] = None
        state["last_error_kind"] = None
        try:
            if not self.token:
                raise GitHubSyncError("GitHub token is not configured")
            self.data_dir.mkdir(parents=True, exist_ok=True)

            committed = False
            final_local: dict[str, bytes] = {}
            final_manifest_raw = b""
            for round_number in range(1, self.max_ref_attempts + 1):
                counts = {"uploaded": 0, "downloaded": 0, "merged": 0, "recovered": 0, "baseline_reconciled": 0, "quarantined_remote": 0}
                self._baseline_reconciled = 0
                self._pending_remote_quarantine = {}
                local_files, invalid_local = self._read_local_files(force_validate=deep_audit)
                head_sha, base_tree_sha, remote_tree = self._get_branch_tree()
                remote_active_count = sum(1 for name in remote_tree if self._managed_name(name))
                remote_quarantine_count = sum(1 for name in remote_tree if name.startswith("_quarantine/"))
                self.logger.info(
                    "GitHub repository inventory loaded • branch=%s • active data files=%s • quarantined originals=%s",
                    self.branch, remote_active_count, remote_quarantine_count,
                    extra={"category": "SYNC"},
                )
                remote_manifest = self._load_remote_manifest(remote_tree)
                expected_files = remote_manifest.get("files", {}) if isinstance(remote_manifest.get("files"), dict) else {}

                candidates = set(local_files) | set(remote_tree) | set(expected_files)
                merged_files: dict[str, bytes] = {}
                candidate_names = [name for name in sorted(candidates) if self._managed_name(name)]
                candidate_total = len(candidate_names)
                for candidate_index, name in enumerate(candidate_names, start=1):
                    if candidate_index == 1 or candidate_index % 25 == 0 or candidate_index == candidate_total:
                        self.logger.info(
                            "Reconciliation progress • %s/%s managed files • current=%s",
                            candidate_index, candidate_total, name,
                            extra={"category": "SYNC"},
                        )
                    local_raw = local_files.get(name)
                    if local_raw is None and name in invalid_local:
                        self.logger.warning("A local history file failed validation during weekly reconciliation", extra={"category": "AUDIT"})
                    remote_raw = self._remote_data_for(name, local_raw, remote_tree.get(name), expected_files.get(name))
                    if remote_raw is not None:
                        try:
                            self._validate_managed_file(name, remote_raw)
                        except ValueError:
                            remote_raw = None

                    chosen = self._merge(name, local_raw, remote_raw)
                    if chosen is None:
                        continue
                    self._validate_managed_file(name, chosen)
                    if name.endswith(".csv") and b"\x00" in chosen:
                        # Only sort/re-serialize files that actually contain the
                        # corruption marker; normal daily syncs avoid a full
                        # rewrite/sort of every historical CSV.
                        chosen = canonicalize_sensor_csv(chosen)
                    merged_files[name] = chosen
                    if local_raw is None:
                        counts["downloaded"] += 1
                    elif remote_raw is not None and hashlib.sha256(local_raw).digest() != hashlib.sha256(remote_raw).digest():
                        if name.endswith(".csv"):
                            counts["merged"] += 1
                        else:
                            counts["merged"] += 1
                    elif name in invalid_local and remote_raw is not None:
                        counts["recovered"] += 1

                # Repair local files atomically. _write_local_file re-reads under
                # the data lock and includes any sensor sample appended meanwhile.
                for name, raw in merged_files.items():
                    before = local_files.get(name)
                    wrote = self._write_local_file(name, raw)
                    if wrote and before is None:
                        counts["recovered"] += 1

                # Re-scan after repairs so the manifest records the exact bytes
                # now present on disk, including sensor data appended mid-sync.
                final_local, final_invalid = self._read_local_files(force_validate=deep_audit)
                if final_invalid:
                    # Do not silently include invalid data in the manifest.
                    for bad_name, reason in final_invalid.items():
                        self.logger.warning("An invalid local history entry was skipped during weekly reconciliation", extra={"category": "AUDIT"})
                missing_required_local = sorted(name for name in required_names if name not in final_local)
                if missing_required_local and "status.json" not in final_local:
                    raise GitHubSyncError(
                        "Required current-day sensor file(s) are missing or invalid and no valid status.json snapshot exists: "
                        + ", ".join(missing_required_local)
                    )
                local_partial_warning = (
                    "Dashboard snapshot published, but current-day data is incomplete; recovery will retry: "
                    + ", ".join(missing_required_local)
                ) if missing_required_local else None
                self._stamp_sync_status(final_local, missing_required_local, state, local_partial_warning)
                new_manifest = self._build_manifest(final_local, cached_manifest=self._load_local_manifest())
                old_entries = expected_files if isinstance(expected_files, dict) else {}
                if old_entries and old_entries == new_manifest.get("files", {}):
                    old_stamp = remote_manifest.get("generated_at")
                    if old_stamp:
                        new_manifest["generated_at"] = old_stamp
                final_manifest_raw = (json.dumps(new_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

                counts["baseline_reconciled"] = int(getattr(self, "_baseline_reconciled", 0))

                # Count files that are not currently represented in the remote tree.
                for name, raw in final_local.items():
                    item = remote_tree.get(name)
                    if not item or item.get("sha") != git_blob_sha(raw):
                        counts["uploaded"] += 1

                changed_now = [
                    name for name, raw in final_local.items()
                    if not remote_tree.get(name) or remote_tree[name].get("sha") != git_blob_sha(raw)
                ]
                historical_changes = [
                    name for name in changed_now
                    if name not in set(required_names) | JSON_DATA_NAMES and is_sensor_csv_name(name)
                ]
                active_day_changes = [name for name in changed_now if name in set(required_names)]
                metadata_changes = [name for name in changed_now if name in JSON_DATA_NAMES]
                history_verified = bool(
                    deep_audit
                    and self._history_audit_verified(
                        changed_now, required_names, final_invalid, missing_required_local
                    )
                )
                audit_verified_at = self._iso_now() if history_verified else None
                self.logger.info(
                    "Reconciliation plan ready • local active=%s • remote active=%s • remote quarantine=%s • changed=%s • history-diff=%s • active-day=%s • JSON=%s",
                    len(final_local), remote_active_count, remote_quarantine_count, len(changed_now),
                    len(historical_changes), len(active_day_changes), len(metadata_changes),
                    extra={"category": "SYNC"},
                )
                if history_verified:
                    # The immutable Git tree inspected in this pass has a fully
                    # verified historical data set. Persist this fact before the
                    # branch update: a concurrent GitHub Actions commit may
                    # reject publication, but must not force another 290-file
                    # audit when only the live day or JSON snapshots changed.
                    state.update({
                        "last_full_audit_at": audit_verified_at,
                        "last_full_audit_files": len(final_local),
                        "last_full_audit_error": None,
                        "last_full_audit_invalid_files": [],
                        "state_recovery_required": False,
                        "recovered_future_markers": [],
                    })
                    self._save_state(state)
                    self.logger.info(
                        "Historical content verified • no historical CSV differences • audit marker saved",
                        extra={"category": "AUDIT"},
                    )
                self._write_manifest_local(final_manifest_raw)
                try:
                    new_commit_sha = self._commit_changes(head_sha, base_tree_sha, remote_tree, final_local, final_manifest_raw)
                    counts["quarantined_remote"] = len(self._last_quarantined_remote_files)
                    committed = bool(new_commit_sha)
                    if new_commit_sha:
                        head_sha = new_commit_sha
                    break
                except GitHubRefConflict:
                    if round_number >= self.max_ref_attempts:
                        raise
                    self.logger.debug("GitHub branch changed; rebuilding sync plan (attempt %s/%s)", round_number + 1, self.max_ref_attempts)
                    continue

            state.update({
                "last_error": None,
                "last_error_kind": None,
                "auth_required": False,
                "auth_error_kind": None,
                "auth_http_status": None,
                "auth_token_fingerprint": None,
                "consecutive_failures": 0,
                **counts,
                "remote_files": remote_active_count,
                "remote_quarantine_files": remote_quarantine_count,
                "local_files": len(final_local),
                "pending_local": 0,
                "pending_known": True,
                "last_commit": head_sha,
                "last_full_audit_at": (
                    (audit_verified_at or self._iso_now())
                    if deep_audit and not missing_required_local else state.get("last_full_audit_at")
                ),
                "last_full_audit_files": (len(final_local) if deep_audit and not missing_required_local else state.get("last_full_audit_files", 0)),
                "last_full_audit_error": (
                    ("Current-day files still need recovery: " + ", ".join(missing_required_local))
                    if deep_audit and missing_required_local else None if deep_audit and not missing_required_local else state.get("last_full_audit_error")
                ),
                "state_recovery_required": False if deep_audit and not missing_required_local else state.get("state_recovery_required", False),
                "recovered_future_markers": [] if deep_audit and not missing_required_local else state.get("recovered_future_markers", []),
                "last_data_sync_complete": not bool(missing_required_local),
                "missing_required_files": list(missing_required_local),
                "last_snapshot_published_at": self._iso_now(),
                "last_complete_sync_at": self._iso_now() if not missing_required_local else state.get("last_complete_sync_at"),
            })
            # The manifest and all data files are now in the same commit, so the
            # queue is durable even if the process exits immediately afterwards.
            verified_required = []
            for name in required_names:
                desired_raw = final_local.get(name)
                desired_sha = git_blob_sha(desired_raw) if desired_raw is not None else None
                remote_sha_before = remote_tree.get(name, {}).get("sha")
                if desired_sha and (remote_sha_before == desired_sha or name in self._last_commit_paths):
                    verified_required.append(name)
            missing_required_remote = sorted(set(required_names) - set(verified_required))
            unverified_present = [name for name in required_names if name in final_local and name not in verified_required]
            if unverified_present:
                raise GitHubSyncError(
                    "Current-day sensor file(s) were not confirmed in the GitHub commit: "
                    + ", ".join(unverified_present)
                )
            if missing_required_remote and "status.json" not in final_local:
                raise GitHubSyncError(
                    "Current-day sensor file(s) are missing and no valid dashboard snapshot was committed: "
                    + ", ".join(missing_required_remote)
                )

            partial_warning = (
                "Dashboard snapshot published, but current-day data is incomplete; recovery will retry: "
                + ", ".join(missing_required_remote)
            ) if missing_required_remote else None
            if not missing_required_remote:
                state["last_success_at"] = self._iso_now()
            state["last_published_paths"] = list(self._last_commit_paths)
            state["last_error"] = partial_warning
            state["last_error_kind"] = "data_recovery" if partial_warning else None
            state["last_data_sync_complete"] = not bool(missing_required_remote)
            state["missing_required_files"] = missing_required_remote
            self._save_state(state)
            return {
                "ok": True,
                "partial": bool(missing_required_remote),
                "snapshot_published": True,
                "error": partial_warning,
                "committed": committed,
                "commit_sha": head_sha if committed else state.get("last_commit"),
                "published_paths": list(self._last_commit_paths),
                "verified_required_files": verified_required,
                "missing_required_files": missing_required_remote,
                **counts,
                "state": state,
                "last_full_audit_at": state.get("last_full_audit_at"),
            }
        except (GitHubAuthenticationError, GitHubPermissionError) as exc:
            state["last_error"] = str(exc)
            if deep_audit:
                state["last_full_audit_error"] = str(exc)
            state["last_error_kind"] = "authentication" if isinstance(exc, GitHubAuthenticationError) else "permissions"
            state["auth_required"] = True
            state["auth_error_kind"] = state["last_error_kind"]
            state["auth_http_status"] = getattr(exc, "status_code", 403 if isinstance(exc, GitHubPermissionError) else 401)
            state["auth_token_fingerprint"] = fingerprint
            state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
            try:
                pending_local, _ = self._read_local_files()
                state["local_files"] = len(pending_local)
                state["pending_local"] = None
                state["pending_known"] = False
            except Exception:
                pass
            self._save_state(state)
            self.logger.error("GitHub sync needs a token or repository-permission update", extra={"category": "SYNC"})
            return {
                "ok": False,
                "error": str(exc),
                "auth_required": True,
                "error_kind": state["last_error_kind"],
                "auth_http_status": state["auth_http_status"],
                "state": state,
                **counts,
            }
        except Exception as exc:
            state["last_error"] = str(exc)
            state["last_error_kind"] = "network_or_sync"
            if deep_audit and not state.get("last_full_audit_at"):
                state["last_full_audit_error"] = str(exc)[:500]
            state["auth_required"] = False
            state["auth_error_kind"] = None
            state["auth_http_status"] = None
            state["auth_token_fingerprint"] = None
            state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
            try:
                pending_local, _ = self._read_local_files()
                state["local_files"] = len(pending_local)
                # During an outage we cannot know which files already match GitHub.
                # Show an explicit unknown state rather than a misleading queue size.
                state["pending_local"] = None
                state["pending_known"] = False
            except Exception:
                pass
            self._save_state(state)
            self.logger.error("Full GitHub reconciliation failed; see the health panel for details", extra={"category": "AUDIT" if deep_audit else "SYNC"})
            return {"ok": False, "error": str(exc), "state": state, **counts}
