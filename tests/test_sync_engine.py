import base64
import hashlib
import json as jsonlib
from pathlib import Path

from sync_engine import GitHubSyncEngine
from sync_core import git_blob_sha, parse_sensor_csv


class FakeResponse:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload


class RejectingGitHub:
    def __init__(self, status_code=401, message="Bad credentials"):
        self.status_code = status_code
        self.message = message
        self.calls = 0

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.calls += 1
        return FakeResponse(self.status_code, {"message": self.message}, headers={"X-RateLimit-Remaining": "10"})


class FakeGitHub:
    def __init__(self, files=None):
        self.files = dict(files or {})
        self.blobs = {}
        self.trees = {}
        self.commits = {}
        self.head = "commit-1"
        tree = self._make_tree(self.files)
        self.commits[self.head] = {"tree": {"sha": tree}}

    def _make_tree(self, files):
        entries = []
        for path, raw in files.items():
            sha = git_blob_sha(raw)
            self.blobs[sha] = raw
            entries.append({"path": path, "type": "blob", "mode": "100644", "sha": sha, "size": len(raw)})
        tree_sha = hashlib.sha1(jsonlib.dumps(entries, sort_keys=True).encode()).hexdigest()
        self.trees[tree_sha] = entries
        return tree_sha

    def request(self, method, url, headers=None, json=None, timeout=None):
        endpoint = url.split("/repos/test/repo/", 1)[-1]
        if method == "GET" and endpoint == "git/ref/heads/main":
            return FakeResponse(200, {"object": {"sha": self.head}})
        if method == "GET" and endpoint.startswith("git/commits/"):
            sha = endpoint.rsplit("/", 1)[-1]
            return FakeResponse(200, self.commits[sha])
        if method == "GET" and endpoint.startswith("git/trees/"):
            sha = endpoint.split("/", 2)[-1].split("?", 1)[0]
            return FakeResponse(200, {"truncated": False, "tree": self.trees[sha]})
        if method == "GET" and endpoint.startswith("git/blobs/"):
            sha = endpoint.rsplit("/", 1)[-1]
            if sha not in self.blobs:
                return FakeResponse(404, {"message": "Not Found"})
            raw = self.blobs[sha]
            return FakeResponse(200, {"encoding": "base64", "content": base64.b64encode(raw).decode()})
        if method == "POST" and endpoint == "git/blobs":
            raw = base64.b64decode(json["content"])
            sha = git_blob_sha(raw)
            self.blobs[sha] = raw
            return FakeResponse(201, {"sha": sha})
        if method == "POST" and endpoint == "git/trees":
            base_tree = json["base_tree"]
            entries = {item["path"]: item for item in self.trees[base_tree]}
            for item in json["tree"]:
                entries[item["path"]] = {**item, "size": len(self.blobs[item["sha"]])}
            tree_sha = hashlib.sha1(jsonlib.dumps(sorted(entries.values(), key=lambda x: x["path"]), sort_keys=True).encode()).hexdigest()
            self.trees[tree_sha] = sorted(entries.values(), key=lambda x: x["path"])
            return FakeResponse(201, {"sha": tree_sha})
        if method == "POST" and endpoint == "git/commits":
            commit_sha = hashlib.sha1((json["tree"] + json["parents"][0]).encode()).hexdigest()
            self.commits[commit_sha] = {"tree": {"sha": json["tree"]}}
            return FakeResponse(201, {"sha": commit_sha})
        if method == "PATCH" and endpoint == "git/refs/heads/main":
            self.head = json["sha"]
            return FakeResponse(200, {"ref": "refs/heads/main"})
        raise AssertionError(f"Unhandled {method} {endpoint}")

    def current_files(self):
        commit = self.commits[self.head]
        tree = self.trees[commit["tree"]["sha"]]
        return {
            item["path"][5:]: self.blobs[item["sha"]]
            for item in tree if item["path"].startswith("data/")
        }


def make_engine(tmp_path, remote_files):
    fake = FakeGitHub({f"data/{name}": raw for name, raw in remote_files.items()})
    engine = GitHubSyncEngine(
        data_dir=tmp_path,
        owner="test",
        repo="repo",
        branch="main",
        token="test-token",
        session=fake,
        timeout=3,
    )
    return engine, fake


def test_two_way_sync_merges_local_and_remote_and_restores_missing_file(tmp_path):
    local_csv = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:10,23.1,41\n"
    remote_csv = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:20,23.2,42\n"
    remote_only = b"time,temperature,humidity\n13:00:00,24.0,45\n"
    (tmp_path / "esp32_1_2026-12-18.csv").write_bytes(local_csv)
    engine, fake = make_engine(tmp_path, {
        "esp32_1_2026-12-18.csv": remote_csv,
        "esp32_s3_2026-12-18.csv": remote_only,
    })

    result = engine.sync_once()
    assert result["ok"] is True
    local_merged = (tmp_path / "esp32_1_2026-12-18.csv").read_bytes()
    assert b"12:00:10" in local_merged and b"12:00:20" in local_merged
    assert parse_sensor_csv((tmp_path / "esp32_s3_2026-12-18.csv").read_bytes()) == parse_sensor_csv(remote_only)
    remote_after = fake.current_files()
    assert remote_after["esp32_1_2026-12-18.csv"] == local_merged
    assert "sync_manifest.json" in remote_after
    manifest = jsonlib.loads(remote_after["sync_manifest.json"])
    assert manifest["files"]["esp32_1_2026-12-18.csv"]["rows"] == 3


def test_two_way_sync_uploads_local_only_files_without_overwriting_other_remote_files(tmp_path):
    local = b"time,temperature,humidity\n12:30:00,22.0,39.0\n"
    remote = b"time,temperature,humidity\n11:00:00,21.0,38.0\n"
    (tmp_path / "esp32_s3_2026-12-18.csv").write_bytes(local)
    engine, fake = make_engine(tmp_path, {"esp32_1_2026-12-18.csv": remote})

    result = engine.sync_once()
    assert result["ok"] is True
    current = fake.current_files()
    assert parse_sensor_csv(current["esp32_1_2026-12-18.csv"]) == parse_sensor_csv(remote)
    assert parse_sensor_csv(current["esp32_s3_2026-12-18.csv"]) == [{"time": "12:30:00", "temperature": 22.0, "humidity": 39.0}]


def test_sync_no_token_is_reported_without_destroying_local_data(tmp_path):
    local = b"time,temperature,humidity\n12:00:00,23,40\n"
    path = tmp_path / "esp32_1_2026-12-18.csv"
    path.write_bytes(local)
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "")
    result = engine.sync_once()
    assert result["ok"] is False
    assert path.read_bytes() == local
    assert "token" in result["error"].lower()


def test_sync_restores_a_missing_remote_file_from_manifest_blob(tmp_path):
    local = b"time,temperature,humidity\n12:00:00,23,40\n"
    # First sync establishes a manifest and immutable Git blob reference.
    (tmp_path / "esp32_1_2026-12-18.csv").write_bytes(local)
    engine, fake = make_engine(tmp_path, {})
    assert engine.sync_once()["ok"] is True
    baseline = fake.current_files()
    original_manifest = jsonlib.loads(baseline["sync_manifest.json"])
    expected_sha = original_manifest["files"]["esp32_1_2026-12-18.csv"]["git_blob_sha"]

    # Simulate a remote deletion while local copy is also absent.
    (tmp_path / "esp32_1_2026-12-18.csv").unlink()
    manifest_only = {"data/sync_manifest.json": baseline["sync_manifest.json"]}
    tree = fake._make_tree(manifest_only)
    fake.commits[fake.head] = {"tree": {"sha": tree}}
    assert engine.sync_once()["ok"] is True
    assert parse_sensor_csv((tmp_path / "esp32_1_2026-12-18.csv").read_bytes()) == [{"time": "12:00:00", "temperature": 23.0, "humidity": 40.0}]
    assert expected_sha in fake.blobs


def test_sync_recovers_same_length_or_joint_truncation_from_manifest_baseline(tmp_path):
    original = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:10,23.1,41\n12:00:20,23.2,42\n"
    path = tmp_path / "esp32_1_2026-12-18.csv"
    path.write_bytes(original)
    engine, fake = make_engine(tmp_path, {})
    assert engine.sync_once()["ok"] is True
    baseline = fake.current_files()
    manifest_raw = baseline["sync_manifest.json"]

    # Simulate both copies being overwritten by the same shorter valid CSV,
    # while the old manifest still points at the known-good Git blob.
    truncated = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:20,23.2,42\n"
    path.write_bytes(truncated)
    changed_tree = fake._make_tree({
        "data/esp32_1_2026-12-18.csv": truncated,
        "data/sync_manifest.json": manifest_raw,
    })
    fake.commits[fake.head] = {"tree": {"sha": changed_tree}}

    result = engine.sync_once()
    assert result["ok"] is True
    rows = parse_sensor_csv(path.read_bytes())
    assert [row["time"] for row in rows] == ["12:00:00", "12:00:10", "12:00:20"]
    assert parse_sensor_csv(fake.current_files()["esp32_1_2026-12-18.csv"]) == rows


def test_local_manifest_hash_cache_skips_reparsing_unchanged_files(tmp_path, monkeypatch):
    import sync_engine
    from sync_core import build_manifest

    name = "esp32_1_2026-12-18.csv"
    raw = b"time,temperature,humidity\n12:00:00,23.0,40.0\n"
    (tmp_path / name).write_bytes(raw)
    (tmp_path / "sync_manifest.json").write_text(jsonlib.dumps(build_manifest({name: raw})), encoding="utf-8")
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "test-token")

    def should_not_parse(*_args, **_kwargs):
        raise AssertionError("unchanged manifest-backed CSV should not be reparsed")

    monkeypatch.setattr(sync_engine, "validate_managed_file", should_not_parse)
    files, invalid = engine._read_local_files()
    assert invalid == {}
    assert files[name] == raw


def test_sync_canonicalizes_recoverable_nul_corruption(tmp_path):
    damaged = b"time,temperature,humidity\n\x00\x00\x0012:00:00,23.5,40\n"
    name = "esp32_1_2026-12-18.csv"
    path = tmp_path / name
    path.write_bytes(damaged)
    engine, fake = make_engine(tmp_path, {})

    result = engine.sync_once()
    assert result["ok"] is True
    clean = path.read_bytes()
    assert b"\x00" not in clean
    assert parse_sensor_csv(clean) == [{"time": "12:00:00", "temperature": 23.5, "humidity": 40.0}]
    assert fake.current_files()[name] == clean


def test_invalid_token_is_classified_and_not_retried_until_credential_changes(tmp_path):
    local = b"time,temperature,humidity\n12:00:00,23,40\n"
    (tmp_path / "esp32_1_2026-12-18.csv").write_bytes(local)
    rejecting = RejectingGitHub(401, "Bad credentials")
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "invalid-token", session=rejecting, timeout=3)

    first = engine.sync_once()
    assert first["ok"] is False
    assert first["auth_required"] is True
    assert first["error_kind"] == "authentication"
    assert engine.status()["auth_required"] is True
    assert engine.status()["auth_http_status"] == 401
    assert rejecting.calls == 1
    assert (tmp_path / "esp32_1_2026-12-18.csv").read_bytes() == local

    second = engine.sync_once()
    assert second["auth_required"] is True
    assert rejecting.calls == 1  # no repeated 401 storm

    engine.token = "rotated-valid-token"
    engine.session = FakeGitHub({})
    recovered = engine.sync_once()
    assert recovered["ok"] is True
    assert engine.status()["auth_required"] is False


def test_github_403_is_reported_as_missing_repository_permissions(tmp_path):
    rejecting = RejectingGitHub(403, "Resource not accessible by personal access token")
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "valid-but-limited", session=rejecting, timeout=3)
    result = engine.sync_once()
    assert result["ok"] is False
    assert result["error_kind"] == "permissions"
    assert result["auth_required"] is True
    assert result["state"]["auth_http_status"] == 403
    assert "Contents: Read and write" in result["error"]


def test_github_403_bad_credentials_is_authentication_not_permissions(tmp_path):
    rejecting = RejectingGitHub(403, "Bad credentials")
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "invalid-token", session=rejecting, timeout=3)
    result = engine.sync_once()
    assert result["ok"] is False
    assert result["error_kind"] == "authentication"
    assert result["auth_required"] is True
    assert result["state"]["auth_http_status"] == 403


def test_sensor_sample_appended_during_sync_is_preserved_in_local_and_cloud_copy(tmp_path, monkeypatch):
    import sync_engine

    name = "esp32_1_2026-12-18.csv"
    initial = b"time,temperature,humidity\n12:00:00,23.0,40.0\n"
    appended = b"12:00:05,23.1,40.2\n"
    path = tmp_path / name
    path.write_bytes(initial)
    engine, fake = make_engine(tmp_path, {name: initial})
    original_read = engine._read_local_files
    injected = {"done": False}

    def read_then_append(force_validate=False):
        snapshot = original_read(force_validate=force_validate)
        if not injected["done"]:
            with path.open("ab") as handle:
                handle.write(appended)
            injected["done"] = True
        return snapshot

    monkeypatch.setattr(engine, "_read_local_files", read_then_append)
    result = engine.sync_once()
    assert result["ok"] is True
    local_rows = parse_sensor_csv(path.read_bytes())
    remote_rows = parse_sensor_csv(fake.current_files()[name])
    assert [row["time"] for row in local_rows] == ["12:00:00", "12:00:05"]
    assert [row["time"] for row in remote_rows] == ["12:00:00", "12:00:05"]


def test_deep_audit_forces_full_validation_and_persists_timestamp(tmp_path, monkeypatch):
    import sync_engine

    name = "esp32_s3_2026-12-18.csv"
    raw = b"time,temperature,humidity\n12:00:00,27.0,35.0\n"
    (tmp_path / name).write_bytes(raw)
    engine, _ = make_engine(tmp_path, {name: raw})
    assert engine.sync_once()["ok"] is True

    calls = []
    original_validate = sync_engine.validate_managed_file

    def tracked_validate(filename, contents):
        calls.append(filename)
        return original_validate(filename, contents)

    monkeypatch.setattr(sync_engine, "validate_managed_file", tracked_validate)
    result = engine.sync_once(deep_audit=True)
    assert result["ok"] is True
    assert name in calls
    assert result["last_full_audit_at"]
    state = engine.status()
    assert state["last_full_audit_at"] == result["last_full_audit_at"]
    assert state["last_full_audit_files"] >= 1


def test_local_integrity_audit_runs_without_github_and_detects_missing_or_invalid_files(tmp_path):
    good_name = "esp32_1_2026-12-18.csv"
    bad_name = "esp32_s3_2026-12-18.csv"
    good_raw = b"time,temperature,humidity\n12:00:00,24.0,41.0\n"
    (tmp_path / good_name).write_bytes(good_raw)
    (tmp_path / bad_name).write_bytes(b"not,a,sensor,csv\ninvalid\n")
    # The manifest is intentionally local-only here: no GitHub credentials or
    # network requests are needed to audit the data folder.
    (tmp_path / "sync_manifest.json").write_text(jsonlib.dumps({
        "schema_version": 1,
        "files": {good_name: {"sha256": hashlib.sha256(good_raw).hexdigest()},
                  "esp32_1_2026-12-17.csv": {"sha256": "0" * 64}},
    }), encoding="utf-8")
    engine = GitHubSyncEngine(
        data_dir=tmp_path, owner="test", repo="repo", branch="main", token="",
    )

    result = engine.audit_local_store()

    assert result["ok"] is False
    assert result["files_checked"] >= 3
    assert bad_name in result["invalid_files"]
    assert "esp32_1_2026-12-17.csv" in result["invalid_files"]
    state = engine.status()
    assert state["last_full_audit_at"] == result["last_full_audit_at"]
    assert state["last_full_audit_error"]


def test_sync_verifies_required_current_day_files_are_in_remote_commit(tmp_path):
    name = "esp32_1_2026-12-18.csv"
    raw = b"time,temperature,humidity\n12:00:00,23.0,40.0\n12:00:10,23.1,40.2\n"
    (tmp_path / name).write_bytes(raw)
    engine, fake = make_engine(tmp_path, {})
    result = engine.sync_once(required_files=[name])
    assert result["ok"] is True
    assert result["verified_required_files"] == [name]
    assert name in result["published_paths"]
    published = fake.current_files()[name]
    assert parse_sensor_csv(published) == parse_sensor_csv(raw)


def test_sync_fails_clearly_when_required_current_day_file_is_not_present_locally(tmp_path):
    engine, _ = make_engine(tmp_path, {})
    result = engine.sync_once(required_files=["esp32_s3_2026-12-18.csv"])
    assert result["ok"] is False
    assert "Required current-day sensor file" in result["error"]


def test_sync_replaces_future_dated_remote_status_with_current_local_snapshot(tmp_path):
    import datetime as dt
    import json

    local_status = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "nodes": {"fresh": True}, "server": {}}
    future_status = {"generated_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).isoformat(), "nodes": {"stale": True}, "server": {}}
    local_raw = (json.dumps(local_status) + "\n").encode()
    future_raw = (json.dumps(future_status) + "\n").encode()
    (tmp_path / "status.json").write_bytes(local_raw)
    engine, fake = make_engine(tmp_path, {"status.json": future_raw})
    result = engine.sync_once()
    assert result["ok"] is True
    published = json.loads(fake.current_files()["status.json"].decode())
    assert published["nodes"] == {"fresh": True}


def test_failed_required_file_verification_does_not_advance_last_success(tmp_path, monkeypatch):
    import json
    name = "esp32_1_2026-12-18.csv"
    (tmp_path / name).write_bytes(b"time,temperature,humidity\n12:00:00,23.0,40.0\n")
    engine, _fake = make_engine(tmp_path, {})
    previous_success = "2026-12-18T10:00:00Z"
    engine.state_path.write_text(json.dumps({"last_success_at": previous_success}), encoding="utf-8")
    monkeypatch.setattr(engine, "_commit_changes", lambda *_args, **_kwargs: None)
    result = engine.sync_once(required_files=[name])
    assert result["ok"] is False
    assert result["state"]["last_success_at"] == previous_success


def test_invalid_remote_status_preserves_valid_local_copy_without_manifest_backup(tmp_path):
    local = jsonlib.dumps({"generated_at": "2026-12-18T12:00:00Z", "nodes": {}, "server": {}}).encode()
    remote = b"{ definitely-not-json"
    engine, fake = make_engine(tmp_path, {"status.json": remote})
    remote_sha = git_blob_sha(remote)
    recovered = engine._remote_data_for("status.json", local, {"sha": remote_sha}, None)
    assert recovered == local
