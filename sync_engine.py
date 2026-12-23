"""Conflict-safe two-way reconciliation between local sensor history and GitHub.

The engine is deliberately conservative: it never deletes a remote data file,
merges append-only sensor CSV rows, validates both copies before replacement,
uses a manifest to detect truncation, and publishes all changed paths in one
Git commit. Network and ref-update failures leave local files untouched except
for safe repairs from a validated remote copy.
"""
from __future__ import annotations

import base64
import datetime as dt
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
            "User-Agent": "PySmartHome-PC/5.0.0",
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
                if response.status_code in (409, 422) and method.upper() == "PATCH" and "/git/refs/" in endpoint:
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
            if name == MANIFEST_NAME or self._managed_name(name):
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
                    self._validate_managed_file(name, current)
                    if name.endswith(".csv"):
                        raw, _ = merge_sensor_csv(current, raw)
                    else:
                        raw = self._merge_json_data(name, current, raw)
                except (OSError, ValueError):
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
                # Any remote deviation from the last verified manifest revision
                # is unioned with that immutable baseline. Checking only row
                # counts misses same-length truncation/replacement damage.
                if expected_git_sha and not remote_matches_manifest:
                    backup = self._expected_backup(expected)
                    if backup is not None:
                        self._validate_managed_file(name, backup)
                        if name.endswith(".csv"):
                            current, _ = merge_sensor_csv(current, backup)
                        else:
                            current = self._merge_json_data(name, current, backup)
                        self._baseline_reconciled = getattr(self, "_baseline_reconciled", 0) + 1
                        self.logger.debug("Merged %s with its last verified manifest revision", name)
                return current
            except ValueError:
                # A corrupt remote status/manifest must not discard a valid
                # local copy merely because no immutable manifest backup exists.
                # Prefer the validated local snapshot, then the verified blob.
                if local_raw is not None:
                    try:
                        self._validate_managed_file(name, local_raw)
                        self.logger.warning("A repository data file failed validation; keeping the verified local copy", extra={"category": "SYNC"})
                        return local_raw
                    except ValueError:
                        pass
                backup = self._expected_backup(expected)
                if backup is not None:
                    try:
                        self._validate_managed_file(name, backup)
                        self.logger.debug("Remote %s failed validation; recovered its last verified revision", name)
                        return backup
                    except ValueError:
                        pass
                self.logger.error("Repository data validation failed; no verified backup is available", extra={"category": "SYNC"})
                return None

        # A file referenced by the last valid manifest may have been deleted
        # from the current tree. Git still retains its blob while it is reachable
        # from repository history, so recover it by its recorded object SHA.
        backup = self._expected_backup(expected)
        if backup is not None:
            try:
                self._validate_managed_file(name, backup)
                self.logger.info("Recovered missing remote history file %s from its verified manifest backup", name)
                return backup
            except ValueError:
                return None
        return None

    @staticmethod
    def _merge(name: str, local_raw: bytes | None, remote_raw: bytes | None) -> bytes | None:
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

        # This is the explicitly scheduled full-history path. Reconcile all
        # changed blobs into the existing data subtree, never flatten paths at
        # the repository root.
        root_tree = self._request("GET", f"git/trees/{base_tree_sha}").json()
        data_entry = next((item for item in root_tree.get("tree", []) if item.get("path") == "data" and item.get("type") == "tree"), None)
        data_tree_sha = str(data_entry.get("sha")) if data_entry and data_entry.get("sha") else None
        changed: list[dict[str, str]] = []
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
            "message": "data: weekly full-history reconciliation",
            "tree": new_root_tree_sha,
            "parents": [head_sha],
        }).json().get("sha")
        if not commit_sha:
            raise GitHubSyncError("GitHub did not return the reconciliation commit SHA")
        self._request("PATCH", f"git/refs/heads/{quote(self.branch, safe='')}", {
            "sha": commit_sha,
            "force": False,
        })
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
            trusted = (
                isinstance(cached_hash, str)
                and digest == cached_hash
                and (cached_size is None or cached_size == len(raw))
                and b"\x00" not in raw
            )
            if not trusted:
                try:
                    self._validate_managed_file(name, raw)
                except ValueError as exc:
                    invalid[name] = str(exc)
                    files.pop(name, None)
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
                        raise GitHubSyncError(f"Required current-day sensor file is missing or invalid locally and no verified GitHub copy exists: {name}")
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
            if missing_required:
                raise GitHubSyncError("Current-day sensor file(s) became unavailable before commit: " + ", ".join(missing_required))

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
                final_sha = git_blob_sha(final_local[name])
                old_sha = remote_scope.get(name, {}).get("sha")
                if old_sha == final_sha or name in self._last_commit_paths:
                    verified_required.append(name)
            if set(verified_required) != set(required_names):
                raise GitHubSyncError("GitHub did not confirm every required active-day sensor file")

            state.update({
                "last_error": None, "last_error_kind": None, "auth_required": False,
                "auth_error_kind": None, "auth_http_status": None, "auth_token_fingerprint": None,
                "consecutive_failures": 0, **counts,
                "remote_files": len(preserved_entries),
                "local_files_scoped": len(final_local),
                "pending_local": None, "pending_known": True,
                "last_commit": commit_sha or state.get("last_commit"),
                "last_success_at": self._iso_now(),
                "last_published_paths": list(self._last_commit_paths),
                "last_sync_scope": "active_day",
            })
            self._save_state(state)
            return {
                "ok": True, "committed": bool(commit_sha), "commit_sha": commit_sha or state.get("last_commit"),
                "published_paths": list(self._last_commit_paths), "verified_required_files": verified_required,
                "scope": "active_day", "historical_files_inspected": 0,
                **counts, "state": state, "last_full_audit_at": state.get("last_full_audit_at"),
            }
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
        counts = {"uploaded": 0, "downloaded": 0, "merged": 0, "recovered": 0, "baseline_reconciled": 0}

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
                counts = {"uploaded": 0, "downloaded": 0, "merged": 0, "recovered": 0, "baseline_reconciled": 0}
                self._baseline_reconciled = 0
                local_files, invalid_local = self._read_local_files(force_validate=deep_audit)
                head_sha, base_tree_sha, remote_tree = self._get_branch_tree()
                self.logger.info(
                    "GitHub repository inventory loaded • branch=%s • managed remote files=%s",
                    self.branch, len(remote_tree), extra={"category": "SYNC"},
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

                missing_required_local = [name for name in required_names if name not in final_local]
                if missing_required_local:
                    raise GitHubSyncError(
                        "Required current-day sensor file(s) are missing or invalid locally: "
                        + ", ".join(missing_required_local)
                    )

                changed_now = [
                    name for name, raw in final_local.items()
                    if not remote_tree.get(name) or remote_tree[name].get("sha") != git_blob_sha(raw)
                ]
                self.logger.info(
                    "Reconciliation plan ready • local=%s • remote=%s • changed=%s • active-day required=%s",
                    len(final_local), len(remote_tree), len(changed_now), len(required_names),
                    extra={"category": "SYNC"},
                )
                self._write_manifest_local(final_manifest_raw)
                try:
                    new_commit_sha = self._commit_changes(head_sha, base_tree_sha, remote_tree, final_local, final_manifest_raw)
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
                "remote_files": len(remote_tree),
                "local_files": len(final_local),
                "pending_local": 0,
                "pending_known": True,
                "last_commit": head_sha,
                "last_full_audit_at": (self._iso_now() if deep_audit else state.get("last_full_audit_at")),
                "last_full_audit_files": (len(final_local) if deep_audit else state.get("last_full_audit_files", 0)),
                "last_full_audit_error": None if deep_audit else state.get("last_full_audit_error"),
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
            if missing_required_remote:
                raise GitHubSyncError(
                    "Current-day sensor file(s) were not confirmed in the GitHub commit: "
                    + ", ".join(missing_required_remote)
                )

            # Only advance the successful-sync clock after the required active-day
            # files have been verified as present in this commit or already at the
            # exact desired Git blob SHA. A failed verification must not look fresh.
            state["last_success_at"] = self._iso_now()
            state["last_published_paths"] = list(self._last_commit_paths)
            self._save_state(state)
            return {
                "ok": True,
                "committed": committed,
                "commit_sha": head_sha if committed else state.get("last_commit"),
                "published_paths": list(self._last_commit_paths),
                "verified_required_files": verified_required,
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
