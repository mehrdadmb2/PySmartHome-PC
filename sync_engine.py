"""Conflict-safe two-way reconciliation between local sensor history and GitHub.

The engine is deliberately conservative: it never deletes a remote data file,
merges append-only sensor CSV rows, validates both copies before replacement,
uses a manifest to detect truncation, and publishes all changed paths in one
Git commit. Network and ref-update failures leave local files untouched except
for safe repairs from a validated remote copy.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
import threading
import time
from pathlib import Path
from typing import Any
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
            "User-Agent": "PySmartHome-PC/4.6.0",
        }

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
                        wait_seconds = max(0, int(reset) - int(time.time())) if reset else 60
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

    def _read_local_files(
        self,
        force_validate: bool = False,
        names: set[str] | None = None,
    ) -> tuple[dict[str, bytes], dict[str, str]]:
        """Take a stable byte snapshot of all files or an explicit narrow scope.

        Five-minute publication supplies only today's sensor CSVs and status.json.
        The 24-hour deep audit intentionally leaves ``names`` unset and validates
        the complete history. Validation stays outside ``io_lock`` so sensor
        collection can continue while an audit parses large historical CSV files.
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
            if names is not None and path.name not in names:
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
                is_trusted_unchanged = (
                    not force_validate
                    and isinstance(cached_hash, str)
                    and digest == cached_hash
                    and (cached_size is None or cached_size == len(raw))
                    and b"\x00" not in raw
                )
                if not is_trusted_unchanged:
                    validate_managed_file(path.name, raw)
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
                    validate_managed_file(name, current)
                    if name.endswith(".csv"):
                        raw, _ = merge_sensor_csv(current, raw)
                    else:
                        raw = merge_json_data(name, current, raw)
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
            self.logger.warning("Remote sync manifest is unreadable; full content validation will be used: %s", exc)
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
                validate_managed_file(name, current)
                # Any remote deviation from the last verified manifest revision
                # is unioned with that immutable baseline. Checking only row
                # counts misses same-length truncation/replacement damage.
                if expected_git_sha and not remote_matches_manifest:
                    backup = self._expected_backup(expected)
                    if backup is not None:
                        validate_managed_file(name, backup)
                        if name.endswith(".csv"):
                            current, _ = merge_sensor_csv(current, backup)
                        else:
                            current = merge_json_data(name, current, backup)
                        self._baseline_reconciled = getattr(self, "_baseline_reconciled", 0) + 1
                        self.logger.debug("Merged %s with its last verified manifest revision", name)
                return current
            except ValueError:
                backup = self._expected_backup(expected)
                if backup is not None:
                    try:
                        validate_managed_file(name, backup)
                        self.logger.debug("Remote %s failed validation; recovered its last verified revision", name)
                        return backup
                    except ValueError:
                        pass
                self.logger.warning(
                    "Remote %s is invalid and has no verified backup; a valid local copy, if present, will replace it",
                    name,
                )
                return None

        # A file referenced by the last valid manifest may have been deleted
        # from the current tree. Git still retains its blob while it is reachable
        # from repository history, so recover it by its recorded object SHA.
        backup = self._expected_backup(expected)
        if backup is not None:
            try:
                validate_managed_file(name, backup)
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
            return merge_json_data(name, local_raw, remote_raw)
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
        changed: list[dict[str, str]] = []
        self._last_commit_paths = []
        for name, raw in sorted(desired.items()):
            path = f"data/{name}"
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
            changed.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

        if not changed:
            return None

        self._last_commit_paths = [item["path"][5:] for item in changed if item.get("path", "").startswith("data/")]
        tree = self._request("POST", "git/trees", {
            "base_tree": base_tree_sha,
            "tree": changed,
        }).json()
        tree_sha = tree.get("sha")
        if not tree_sha:
            raise GitHubSyncError("GitHub did not return the new tree SHA")
        commit = self._request("POST", "git/commits", {
            "message": "data: reconcile local and GitHub sensor history",
            "tree": tree_sha,
            "parents": [head_sha],
        }).json()
        commit_sha = commit.get("sha")
        if not commit_sha:
            raise GitHubSyncError("GitHub did not return the new commit SHA")
        self._request("PATCH", f"git/refs/heads/{quote(self.branch, safe='')}", {
            "sha": commit_sha,
            "force": False,
        })
        return commit_sha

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
            "last_sync_scope": None,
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
                # Sync and the independent 24-hour auditor may finish close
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
            self.logger.warning("Could not persist sync status: %s", exc)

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

            completed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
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
                    "24-hour local data integrity audit completed with %s issue(s) across %s files",
                    len(invalid), checked,
                )
            else:
                self.logger.info(
                    "24-hour local data integrity audit passed • files=%s • duration=%.2fs",
                    checked, result["duration_seconds"],
                )
            return result
        except Exception as exc:
            completed_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            state.update({
                "last_full_audit_at": completed_at,
                "last_full_audit_files": len(invalid),
                "last_full_audit_error": str(exc),
                "last_full_audit_invalid_files": sorted(invalid)[:100],
                "last_full_audit_duration_seconds": round(time.monotonic() - started, 2),
            })
            self._save_state(state)
            self.logger.exception("24-hour local data integrity audit failed")
            return {
                "ok": False,
                "files_checked": len(invalid),
                "valid_files": 0,
                "invalid_files": invalid,
                "error": str(exc),
                "last_full_audit_at": completed_at,
                "duration_seconds": round(time.monotonic() - started, 2),
            }

    def sync_once(
        self,
        deep_audit: bool = False,
        required_files: list[str] | tuple[str, ...] | None = None,
        daily_only: bool = False,
        active_day: str | None = None,
    ) -> dict[str, Any]:
        """Publish today's sensor files quickly, or reconcile full history on audit.

        ``daily_only`` limits both local reads and remote blob downloads to the
        active Iran-day CSVs plus status.json. The repository tree is read only
        for path/SHA metadata; historical file contents are not downloaded,
        merged, restored, or rewritten until ``deep_audit=True``.
        """
        required_names = sorted({name for name in (required_files or ()) if self._managed_name(name) and name.endswith(".csv")})
        daily_only = bool(daily_only and not deep_audit)
        if daily_only and not active_day:
            # Keep the engine convenient for direct callers/tests while requiring
            # an explicit day from the server in normal operation.
            for name in required_names:
                match = name.rsplit("_", 1)[-1].removesuffix(".csv")
                if len(match) == 10:
                    active_day = match
                    break
        if daily_only:
            if not active_day:
                raise GitHubSyncError("Daily publication requires a valid active_day (YYYY-MM-DD)")
            active_suffix = f"_{active_day}.csv"
            mismatched = [name for name in required_names if not name.endswith(active_suffix)]
            if mismatched:
                raise GitHubSyncError(
                    "Five-minute publication refuses non-current-day CSV targets: " + ", ".join(mismatched)
                )
        self._last_commit_paths = []
        self.logger.info(
            "GitHub sync engine entered • required active-day files=%s • mode=%s",
            len(required_names), "24h-full-history" if deep_audit else "5m-active-day" if daily_only else "legacy-full-reconcile",
            extra={"category": "SYNC"},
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

        state["last_attempt_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        state["last_error"] = None
        state["last_error_kind"] = None
        try:
            if not self.token:
                raise GitHubSyncError("GitHub token is not configured")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if daily_only and not active_day:
                raise GitHubSyncError("Daily publication requires a valid active_day (YYYY-MM-DD)")

            committed = False
            final_local: dict[str, bytes] = {}
            final_manifest_raw = b""
            for round_number in range(1, self.max_ref_attempts + 1):
                counts = {"uploaded": 0, "downloaded": 0, "merged": 0, "recovered": 0, "baseline_reconciled": 0}
                self._baseline_reconciled = 0
                head_sha, base_tree_sha, remote_tree = self._get_branch_tree()
                self.logger.info(
                    "GitHub repository tree loaded • branch=%s • entries=%s • %s",
                    self.branch, len(remote_tree),
                    "path/SHA metadata only; historical blobs are not read in five-minute mode" if daily_only else "full-history audit mode",
                    extra={"category": "SYNC"},
                )
                remote_manifest = self._load_remote_manifest(remote_tree)
                expected_files = remote_manifest.get("files", {}) if isinstance(remote_manifest.get("files"), dict) else {}

                if daily_only:
                    remote_manifest_item = remote_tree.get(MANIFEST_NAME)
                    if remote_manifest_item and not remote_manifest:
                        raise GitHubSyncError(
                            "The remote history manifest is unreadable. Five-minute active-day publishing was stopped "
                            "to avoid replacing historic manifest entries; the 24-hour full audit must repair it first."
                        )
                    if not remote_manifest:
                        local_manifest = self._load_local_manifest()
                        local_entries = local_manifest.get("files", {}) if isinstance(local_manifest, dict) else {}
                        remote_historic = {
                            name for name in remote_tree
                            if is_sensor_csv_name(name) and not name.endswith(f"_{active_day}.csv")
                        }
                        untracked_historic = sorted(remote_historic - set(local_entries if isinstance(local_entries, dict) else {}))
                        if untracked_historic:
                            raise GitHubSyncError(
                                "The repository has historical CSV files but no verified manifest covering them. "
                                "Five-minute publishing will not rewrite that history; run the 24-hour full audit first."
                            )

                if daily_only:
                    active_suffix = f"_{active_day}.csv"
                    target_names = set(required_names)
                    # Recover today's remote file if its local counterpart was
                    # temporarily missing, but never include another date.
                    target_names.update(
                        name for name in remote_tree
                        if self._managed_name(name) and name.endswith(active_suffix)
                        and name.endswith(".csv")
                    )
                    if "status.json" in remote_tree or (self.data_dir / "status.json").is_file():
                        target_names.add("status.json")
                    candidate_names = sorted(name for name in target_names if self._managed_name(name))
                    local_files, invalid_local = self._read_local_files(
                        force_validate=False, names=set(candidate_names),
                    )
                    self.logger.info(
                        "Fast-sync scope locked • active-day=%s • data files=%s • status/manifest metadata only • historical file contents deferred to 24h audit",
                        active_day, ", ".join(candidate_names) or "none",
                        extra={"category": "SYNC"},
                    )
                else:
                    local_files, invalid_local = self._read_local_files(force_validate=deep_audit)
                    candidates = set(local_files) | set(remote_tree) | set(expected_files)
                    candidate_names = [name for name in sorted(candidates) if self._managed_name(name)]
                merged_files: dict[str, bytes] = {}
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
                        self.logger.warning("Local %s failed validation: %s", name, invalid_local[name])
                    remote_raw = self._remote_data_for(name, local_raw, remote_tree.get(name), expected_files.get(name))
                    if remote_raw is not None:
                        try:
                            validate_managed_file(name, remote_raw)
                        except ValueError:
                            remote_raw = None

                    chosen = self._merge(name, local_raw, remote_raw)
                    if chosen is None:
                        continue
                    validate_managed_file(name, chosen)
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
                if daily_only:
                    final_local, final_invalid = self._read_local_files(
                        force_validate=False, names=set(candidate_names),
                    )
                else:
                    final_local, final_invalid = self._read_local_files(force_validate=deep_audit)
                if final_invalid:
                    # Do not silently include invalid data in the manifest.
                    for bad_name, reason in final_invalid.items():
                        self.logger.warning("Skipping invalid local %s from manifest: %s", bad_name, reason)

                if daily_only:
                    # Keep every historic manifest entry byte-for-byte as it was
                    # in the last remote manifest. Only today's CSVs and the
                    # status snapshot receive new hashes in a five-minute cycle.
                    base_manifest = remote_manifest if remote_manifest else self._load_local_manifest()
                    base_entries = base_manifest.get("files", {}) if isinstance(base_manifest, dict) else {}
                    if not isinstance(base_entries, dict):
                        base_entries = {}
                    active_manifest = build_manifest(final_local, cached_manifest=base_manifest)
                    merged_entries = dict(base_entries)
                    merged_entries.update(active_manifest.get("files", {}))
                    new_manifest = {
                        "schema_version": 1,
                        "generated_at": active_manifest.get("generated_at"),
                        "file_count": len(merged_entries),
                        "files": merged_entries,
                    }
                else:
                    new_manifest = build_manifest(final_local, cached_manifest=self._load_local_manifest())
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
                    "Publication plan ready • scoped-local=%s • remote-tree-metadata=%s • changed-in-scope=%s • active-day required=%s • scope=%s",
                    len(final_local), len(remote_tree), len(changed_now), len(required_names),
                    "active-day only" if daily_only else "full history",
                    extra={"category": "AUDIT" if deep_audit else "SYNC"},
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
                    self.logger.warning("GitHub branch changed; rebuilding complete sync plan (attempt %s/%s)", round_number + 1, self.max_ref_attempts)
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
                "local_files": (len(new_manifest.get("files", {})) if daily_only else len(final_local)),
                "last_sync_scope": "active_day" if daily_only else "full_history",
                "pending_local": 0,
                "pending_known": True,
                "last_commit": head_sha,
                "last_full_audit_at": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) if deep_audit else state.get("last_full_audit_at")),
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
            state["last_success_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            state["last_published_paths"] = list(self._last_commit_paths)
            self._save_state(state)
            return {
                "ok": True,
                "committed": committed,
                "commit_sha": head_sha if committed else state.get("last_commit"),
                "published_paths": list(self._last_commit_paths),
                "verified_required_files": verified_required,
                "sync_scope": "active_day" if daily_only else "full_history",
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
            self.logger.error("GitHub sync requires credential action: %s", exc)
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
            self.logger.error("Two-way GitHub sync failed: %s", exc)
            return {"ok": False, "error": str(exc), "state": state, **counts}
