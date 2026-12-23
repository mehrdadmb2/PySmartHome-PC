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
    def __init__(self, files=None, ref_conflicts_remaining=0):
        self.files = dict(files or {})
        self.ref_conflicts_remaining = int(ref_conflicts_remaining)
        self.blobs = {}
        self.trees = {}
        self.commits = {}
        self.head = "commit-1"
        tree = self._make_tree(self.files)
        self.commits[self.head] = {"tree": {"sha": tree}}

    def _tree_sha(self, entries):
        ordered = sorted(entries, key=lambda x: x["path"])
        sha = hashlib.sha1(jsonlib.dumps(ordered, sort_keys=True).encode()).hexdigest()
        self.trees[sha] = ordered
        return sha

    def _make_tree(self, files):
        data_entries = []
        root_entries = []
        for path, raw in files.items():
            if path.startswith("data/"):
                name = path[5:]
                sha = git_blob_sha(raw)
                self.blobs[sha] = raw
                data_entries.append({"path": name, "type": "blob", "mode": "100644", "sha": sha, "size": len(raw)})
            else:
                sha = git_blob_sha(raw)
                self.blobs[sha] = raw
                root_entries.append({"path": path, "type": "blob", "mode": "100644", "sha": sha, "size": len(raw)})
        if data_entries:
            data_sha = self._tree_sha(data_entries)
            root_entries.append({"path": "data", "type": "tree", "mode": "040000", "sha": data_sha})
        return self._tree_sha(root_entries)

    def _flatten_tree(self, root_sha):
        flattened = []
        for item in self.trees[root_sha]:
            if item.get("type") == "tree" and item.get("path") == "data":
                for child in self.trees[item["sha"]]:
                    flattened.append({**child, "path": f"data/{child['path']}"})
            else:
                flattened.append(item)
        return flattened

    def request(self, method, url, headers=None, json=None, timeout=None):
        endpoint = url.split("/repos/test/repo/", 1)[-1]
        if method == "GET" and endpoint == "git/ref/heads/main":
            return FakeResponse(200, {"object": {"sha": self.head}})
        if method == "GET" and endpoint.startswith("git/commits/"):
            sha = endpoint.rsplit("/", 1)[-1]
            return FakeResponse(200, self.commits[sha])
        if method == "GET" and endpoint.startswith("git/trees/"):
            tail = endpoint.split("git/trees/", 1)[1]
            recursive = "recursive=1" in tail
            sha = tail.split("?", 1)[0]
            entries = self._flatten_tree(sha) if recursive else self.trees[sha]
            return FakeResponse(200, {"truncated": False, "tree": entries})
        if method == "GET" and endpoint.startswith("git/blobs/"):
            sha = endpoint.rsplit("/", 1)[-1]
            if sha not in self.blobs:
                return FakeResponse(404, {"message": "Not Found"})
            raw = self.blobs[sha]
            return FakeResponse(200, {"encoding": "base64", "content": base64.b64encode(raw).decode()})
        if method == "GET" and endpoint.startswith("contents/data/"):
            path = endpoint.split("contents/data/", 1)[1].split("?", 1)[0]
            raw = self.current_files().get(path)
            if raw is None:
                return FakeResponse(404, {"message": "Not Found"})
            sha = git_blob_sha(raw)
            return FakeResponse(200, {"type": "file", "name": path, "path": f"data/{path}", "sha": sha, "size": len(raw)})
        if method == "POST" and endpoint == "git/blobs":
            raw = base64.b64decode(json["content"])
            sha = git_blob_sha(raw)
            self.blobs[sha] = raw
            return FakeResponse(201, {"sha": sha})
        if method == "POST" and endpoint == "git/trees":
            base_tree = json.get("base_tree")
            entries = {item["path"]: item for item in self.trees.get(base_tree, [])}
            for item in json["tree"]:
                entry = dict(item)
                # GitHub's Git Trees API deletes an existing path when sha is null.
                if entry.get("sha") is None:
                    entries.pop(item["path"], None)
                    continue
                if entry.get("type") == "blob":
                    entry["size"] = len(self.blobs[item["sha"]])
                entries[item["path"]] = entry
            tree_sha = self._tree_sha(list(entries.values()))
            return FakeResponse(201, {"sha": tree_sha})
        if method == "POST" and endpoint == "git/commits":
            commit_sha = hashlib.sha1((json["tree"] + json["parents"][0]).encode()).hexdigest()
            self.commits[commit_sha] = {"tree": {"sha": json["tree"]}}
            return FakeResponse(201, {"sha": commit_sha})
        if method == "PATCH" and endpoint == "git/refs/heads/main":
            if self.ref_conflicts_remaining > 0:
                self.ref_conflicts_remaining -= 1
                return FakeResponse(422, {"message": "Update is not a fast forward"})
            self.head = json["sha"]
            return FakeResponse(200, {"ref": "refs/heads/main"})
        raise AssertionError(f"Unhandled {method} {endpoint}")

    def current_files(self):
        commit = self.commits[self.head]
        tree = self.trees[commit["tree"]["sha"]]
        data_entry = next((item for item in tree if item.get("path") == "data" and item.get("type") == "tree"), None)
        if not data_entry:
            return {}
        return {
            item["path"]: self.blobs[item["sha"]]
            for item in self.trees[data_entry["sha"]]
            if item.get("type") == "blob"
        }


def make_engine(tmp_path, remote_files, *, clock_now=None, ref_conflicts_remaining=0):
    fake = FakeGitHub({f"data/{name}": raw for name, raw in remote_files.items()}, ref_conflicts_remaining=ref_conflicts_remaining)
    engine = GitHubSyncEngine(
        data_dir=tmp_path,
        owner="test",
        repo="repo",
        branch="main",
        token="test-token",
        session=fake,
        timeout=3,
        clock_now=clock_now,
    )
    return engine, fake


import datetime as dt


def _clock(value="2026-12-23T12:00:00+00:00"):
    return lambda: dt.datetime.fromisoformat(value)


def test_future_remote_filename_is_preserved_in_quarantine_and_removed_from_active_tree(tmp_path):
    future_name = "esp32_1_2026-12-24.csv"
    future_raw = b"time,temperature,humidity\n12:00:00,24.0,41.0\n"
    engine, fake = make_engine(tmp_path, {future_name: future_raw}, clock_now=_clock())

    result = engine.sync_once(deep_audit=True)
    assert result["ok"] is True
    remote_after = fake.current_files()
    assert future_name not in remote_after
    quarantined = [name for name in remote_after if name.startswith("_quarantine/remote_future_filename_date/")]
    assert len(quarantined) == 2
    original_path = next(name for name in quarantined if name.endswith(".original"))
    metadata_path = original_path + ".json"
    assert remote_after[original_path] == future_raw
    metadata = jsonlib.loads(remote_after[metadata_path])
    assert metadata["source_file"] == future_name
    assert metadata["sha256"] == hashlib.sha256(future_raw).hexdigest()
    manifest = jsonlib.loads(remote_after["sync_manifest.json"])
    assert future_name not in manifest["files"]
    local_quarantine = list((tmp_path / "_quarantine" / "remote_future_filename_date").glob("*.original"))
    assert any(path.read_bytes() == future_raw for path in local_quarantine)
    assert result["quarantined_remote"] == 1



def test_invalid_historical_remote_csv_is_preserved_and_removed_from_active_tree(tmp_path):
    bad_name = "esp32_1_2026-12-10.csv"
    bad_raw = b"time,temperature,humidity\n12:00:00,999.0,40.0\n"
    engine, fake = make_engine(tmp_path, {bad_name: bad_raw}, clock_now=_clock())

    result = engine.sync_once(deep_audit=True)
    assert result["ok"] is True
    remote_after = fake.current_files()
    assert bad_name not in remote_after
    quarantined = [name for name in remote_after if name.startswith("_quarantine/remote_invalid_sensor_csv/")]
    assert len(quarantined) == 2
    original_path = next(name for name in quarantined if name.endswith(".original"))
    assert remote_after[original_path] == bad_raw
    metadata = jsonlib.loads(remote_after[original_path + ".json"])
    assert "temperature" in metadata["details"]["validation_error"]
    assert result["quarantined_remote"] == 1
    assert any(p.read_bytes() == bad_raw for p in (tmp_path / "_quarantine" / "remote_invalid_sensor_csv").glob("*.original"))


def test_invalid_remote_csv_is_quarantined_before_verified_local_copy_replaces_it(tmp_path):
    bad_name = "esp32_1_2026-12-10.csv"
    bad_raw = b"time,temperature,humidity\n12:00:00,999.0,40.0\n"
    good_raw = b"time,temperature,humidity\n12:00:00,23.5,40.0\n"
    engine, fake = make_engine(tmp_path, {bad_name: bad_raw}, clock_now=_clock())
    (tmp_path / bad_name).write_bytes(good_raw)

    result = engine.sync_once(deep_audit=True)

    assert result["ok"] is True
    remote_after = fake.current_files()
    assert parse_sensor_csv(remote_after[bad_name]) == parse_sensor_csv(good_raw)
    assert remote_after[bad_name] != bad_raw
    quarantined = [name for name in remote_after if name.startswith("_quarantine/remote_invalid_sensor_csv/")]
    original_path = next(name for name in quarantined if name.endswith(".original"))
    assert remote_after[original_path] == bad_raw
    metadata = jsonlib.loads(remote_after[original_path + ".json"])
    assert metadata["source_file"] == bad_name
    assert metadata["sha256"] == hashlib.sha256(bad_raw).hexdigest()
    assert result["quarantined_remote"] == 1


def test_future_state_markers_are_cleared_using_trusted_clock(tmp_path):
    state = {
        "last_attempt_at": "2026-12-23T10:00:00Z",
        "last_success_at": "2026-12-25T10:00:00Z",
        "last_full_audit_at": "2026-12-24T10:00:00Z",
        "last_error": "old clock skew",
        "consecutive_failures": 5,
    }
    (tmp_path / ".sync-state.json").write_text(jsonlib.dumps(state), encoding="utf-8")
    engine, _ = make_engine(tmp_path, {}, clock_now=_clock())
    loaded = engine._load_state()
    assert loaded["last_attempt_at"] == state["last_attempt_at"]
    assert loaded["last_success_at"] is None
    assert loaded["last_full_audit_at"] is None
    assert loaded["state_recovery_required"] is True
    assert set(loaded["recovered_future_markers"]) == {"last_success_at", "last_full_audit_at"}


def test_full_reconciliation_preserves_existing_quarantine_files(tmp_path):
    future_name = "esp32_s3_2026-12-25.csv"
    future_raw = b"time,temperature,humidity\n12:00:00,25.0,42.0\n"
    preserved_name = "_quarantine/manual/original.csv"
    preserved_raw = b"do-not-delete"
    engine, fake = make_engine(tmp_path, {future_name: future_raw, preserved_name: preserved_raw})
    result = engine.sync_once(deep_audit=True)
    assert result["ok"] is True
    remote_after = fake.current_files()
    assert preserved_name in remote_after
    assert remote_after[preserved_name] == preserved_raw
    assert future_name not in remote_after


def test_two_way_sync_merges_local_and_remote_and_restores_missing_file(tmp_path):
    local_csv = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:10,23.1,41\n"
    remote_csv = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:20,23.2,42\n"
    remote_only = b"time,temperature,humidity\n13:00:00,24.0,45\n"
    (tmp_path / "esp32_1_2026-12-18.csv").write_bytes(local_csv)
    engine, fake = make_engine(tmp_path, {
        "esp32_1_2026-12-18.csv": remote_csv,
        "esp32_s3_2026-12-18.csv": remote_only,
    })

    result = engine.sync_once(deep_audit=True)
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

    result = engine.sync_once(deep_audit=True)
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
    assert engine.sync_once(deep_audit=True)["ok"] is True
    baseline = fake.current_files()
    original_manifest = jsonlib.loads(baseline["sync_manifest.json"])
    expected_sha = original_manifest["files"]["esp32_1_2026-12-18.csv"]["git_blob_sha"]

    # Simulate a remote deletion while local copy is also absent.
    (tmp_path / "esp32_1_2026-12-18.csv").unlink()
    manifest_only = {"data/sync_manifest.json": baseline["sync_manifest.json"]}
    tree = fake._make_tree(manifest_only)
    fake.commits[fake.head] = {"tree": {"sha": tree}}
    assert engine.sync_once(deep_audit=True)["ok"] is True
    assert parse_sensor_csv((tmp_path / "esp32_1_2026-12-18.csv").read_bytes()) == [{"time": "12:00:00", "temperature": 23.0, "humidity": 40.0}]
    assert expected_sha in fake.blobs


def test_sync_recovers_same_length_or_joint_truncation_from_manifest_baseline(tmp_path):
    original = b"time,temperature,humidity\n12:00:00,23.0,40\n12:00:10,23.1,41\n12:00:20,23.2,42\n"
    path = tmp_path / "esp32_1_2026-12-18.csv"
    path.write_bytes(original)
    engine, fake = make_engine(tmp_path, {})
    assert engine.sync_once(deep_audit=True)["ok"] is True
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

    result = engine.sync_once(deep_audit=True)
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

    result = engine.sync_once(required_files=[name])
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
    original_read = engine._read_local_scope
    injected = {"done": False}

    def read_then_append(names):
        snapshot = original_read(names)
        if not injected["done"]:
            with path.open("ab") as handle:
                handle.write(appended)
            injected["done"] = True
        return snapshot

    monkeypatch.setattr(engine, "_read_local_scope", read_then_append)
    result = engine.sync_once(required_files=[name])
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
    assert engine.sync_once(required_files=[name])["ok"] is True

    calls = []
    original_validate = sync_engine.validate_managed_file

    def tracked_validate(filename, contents, **kwargs):
        calls.append(filename)
        return original_validate(filename, contents, **kwargs)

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



def test_regular_five_minute_sync_never_enumerates_or_downloads_historical_csvs(tmp_path, monkeypatch):
    import datetime as dt
    from sync_core import build_manifest

    today_name = f"esp32_1_{dt.date.today().isoformat()}.csv"
    old_name = "esp32_1_2026-08-02.csv"
    today_raw = b"time,temperature,humidity\n12:00:00,23.0,40.0\n"
    old_raw = b"time,temperature,humidity\n12:00:00,18.0,30.0\n"
    (tmp_path / today_name).write_bytes(today_raw)
    (tmp_path / old_name).write_bytes(old_raw)
    manifest = build_manifest({old_name: old_raw, today_name: today_raw})
    (tmp_path / "sync_manifest.json").write_text(jsonlib.dumps(manifest), encoding="utf-8")
    engine, fake = make_engine(tmp_path, {old_name: old_raw, today_name: today_raw})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("regular sync must not scan or reconcile history")

    monkeypatch.setattr(engine, "_get_branch_tree", forbidden)
    monkeypatch.setattr(engine, "_read_local_files", forbidden)
    historical_sha = git_blob_sha(old_raw)
    blob_reads = []
    original_get_blob = engine._get_blob
    def tracked_get_blob(sha):
        blob_reads.append(sha)
        return original_get_blob(sha)
    monkeypatch.setattr(engine, "_get_blob", tracked_get_blob)
    result = engine.sync_once(required_files=[today_name])
    assert result["ok"] is True
    assert result["scope"] == "active_day"
    assert result["historical_files_inspected"] == 0
    assert historical_sha not in blob_reads
    assert (tmp_path / old_name).read_bytes() == old_raw
    assert fake.current_files()[old_name] == old_raw
    assert set(result["published_paths"]).issubset({today_name, "status.json", "sync_manifest.json"})



def test_active_day_sync_does_not_replace_missing_historical_manifest_with_partial_index(tmp_path):
    today_name = "esp32_1_2026-12-19.csv"
    old_name = "esp32_1_2026-08-02.csv"
    today_local = b"time,temperature,humidity\n12:00:00,23.1,40.0\n"
    today_remote = b"time,temperature,humidity\n11:59:50,23.0,39.9\n"
    historic = b"time,temperature,humidity\n12:00:00,18.0,30.0\n"
    (tmp_path / today_name).write_bytes(today_local)
    engine, fake = make_engine(tmp_path, {today_name: today_remote, old_name: historic})

    result = engine.sync_once(required_files=[today_name])

    assert result["ok"] is True
    current = fake.current_files()
    assert old_name in current and current[old_name] == historic
    assert "sync_manifest.json" not in current
    assert parse_sensor_csv(current[today_name]) == [
        {"time": "11:59:50", "temperature": 23.0, "humidity": 39.9},
        {"time": "12:00:00", "temperature": 23.1, "humidity": 40.0},
    ]



def test_active_day_sync_recovers_invalid_local_today_csv_from_remote(tmp_path):
    name = "esp32_1_2026-12-19.csv"
    good = b"time,temperature,humidity\n12:00:00,23.0,40.0\n"
    (tmp_path / name).write_bytes(b"not,a,valid,csv\ncorrupted\n")
    engine, fake = make_engine(tmp_path, {name: good})

    result = engine.sync_once(required_files=[name])

    assert result["ok"] is True
    assert parse_sensor_csv((tmp_path / name).read_bytes()) == parse_sensor_csv(good)
    assert parse_sensor_csv(fake.current_files()[name]) == parse_sensor_csv(good)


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
    monkeypatch.setattr(engine, "_commit_scoped_changes", lambda *_args, **_kwargs: None)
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


def test_cached_future_dated_csv_is_rejected_even_without_full_audit(tmp_path):
    import datetime as dt
    from sync_core import build_manifest

    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    future_name = "esp32_s3_2026-12-24.csv"
    raw = b"time,temperature,humidity\n12:00:00,23.5,45.0\n"
    (tmp_path / future_name).write_bytes(raw)
    (tmp_path / "sync_manifest.json").write_text(
        jsonlib.dumps(build_manifest({future_name: raw})), encoding="utf-8"
    )
    engine = GitHubSyncEngine(
        tmp_path, "test", "repo", "main", "test-token", clock_now=lambda: now
    )
    files, invalid = engine._read_local_files(force_validate=False)
    assert future_name not in files
    assert "future-dated" in invalid[future_name]


def test_cached_current_day_csv_is_checked_for_future_sample_time(tmp_path):
    import datetime as dt
    from sync_core import build_manifest

    # 08:00 UTC is 11:30 in Tehran; the 12:00 row is ahead by 30 minutes.
    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    current_name = "esp32_s3_2026-12-23.csv"
    raw = b"time,temperature,humidity\n12:00:00,23.5,45.0\n"
    (tmp_path / current_name).write_bytes(raw)
    (tmp_path / "sync_manifest.json").write_text(
        jsonlib.dumps(build_manifest({current_name: raw})), encoding="utf-8"
    )
    engine = GitHubSyncEngine(
        tmp_path, "test", "repo", "main", "test-token", clock_now=lambda: now
    )
    files, invalid = engine._read_local_files(force_validate=False)
    assert current_name not in files
    assert "ahead of trusted server time" in invalid[current_name]



def test_repair_quarantines_future_named_files_without_losing_original_bytes(tmp_path):
    import datetime as dt
    trusted_now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)  # 11:30 Tehran
    future_name = "esp32_1_2026-12-24.csv"
    original = b"time,temperature,humidity\n10:00:00,22.0,40.0\n"
    path = tmp_path / future_name
    path.write_bytes(original)
    engine, _ = make_engine(tmp_path, {}, clock_now=lambda: trusted_now)

    report = engine.repair_local_store()

    assert report["ok"] is True
    assert report["future_files"] == 1
    assert not path.exists()
    backups = list((tmp_path / "_quarantine" / "future_filename_date").glob("*.original"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original


def test_repair_filters_future_rows_and_preserves_full_original_csv(tmp_path):
    import datetime as dt
    trusted_now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)  # 11:30 Tehran
    name = "esp32_s3_2026-12-23.csv"
    original = (
        b"time,temperature,humidity\n"
        b"11:00:00,25.0,22.0\n"
        b"12:00:00,25.1,22.1\n"
    )
    path = tmp_path / name
    path.write_bytes(original)
    engine, _ = make_engine(tmp_path, {}, clock_now=lambda: trusted_now)

    report = engine.repair_local_store()

    assert report["ok"] is True
    assert report["future_rows"] == 1
    assert parse_sensor_csv(path.read_bytes()) == [{"time": "11:00:00", "temperature": 25.0, "humidity": 22.0}]
    backups = list((tmp_path / "_quarantine" / "future_sample_rows").glob("*.original"))
    assert backups and backups[0].read_bytes() == original


def test_current_day_csv_is_revalidated_even_when_manifest_hash_matches(tmp_path):
    import datetime as dt
    from sync_core import build_manifest
    trusted_now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)  # 11:30 Tehran
    name = "esp32_1_2026-12-23.csv"
    future = b"time,temperature,humidity\n23:59:00,23.0,40.0\n"
    (tmp_path / name).write_bytes(future)
    (tmp_path / "sync_manifest.json").write_text(jsonlib.dumps(build_manifest({name: future})), encoding="utf-8")
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "test-token", clock_now=lambda: trusted_now)

    files, invalid, _ = engine._read_local_scope({name})

    assert name not in files
    assert name in invalid
    assert not (tmp_path / name).exists()
    preserved = list((tmp_path / "_quarantine" / "invalid_local_csv").glob("*.original"))
    assert preserved and preserved[0].read_bytes() == future


def test_active_sync_publishes_status_when_current_day_csv_has_no_verified_copy(tmp_path):
    import datetime as dt
    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    name = "esp32_1_2026-12-23.csv"
    invalid_active = b"time,temperature,humidity\n23:59:00,23.0,40.0\n"
    iran_now = now.astimezone(dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran"))
    future_marker = (now + dt.timedelta(days=2)).isoformat()
    local_status = jsonlib.dumps({
        "generated_at": iran_now.isoformat(),
        "nodes": {"esp32_1": {"online": True, "last_seen": future_marker}},
        "server": {"active_day": "2026-12-23", "last_full_audit_at": future_marker, "last_successful_sync_at": future_marker, "sync_in_progress": True},
    }).encode()
    (tmp_path / name).write_bytes(invalid_active)
    (tmp_path / "status.json").write_bytes(local_status)
    engine, fake = make_engine(tmp_path, {name: invalid_active}, clock_now=lambda: now)

    result = engine.sync_once(required_files=[name])

    assert result["ok"] is True
    assert result["partial"] is True
    assert result["snapshot_published"] is True
    assert result["missing_required_files"] == [name]
    assert "status.json" in fake.current_files()
    public_status = jsonlib.loads(fake.current_files()["status.json"])
    assert public_status["server"]["last_data_sync_complete"] is False
    assert public_status["server"]["sync_in_progress"] is False
    assert public_status["server"]["last_successful_sync_at"] is None
    assert public_status["server"]["last_full_audit_at"] is None
    assert public_status["nodes"]["esp32_1"]["last_seen"] is None
    assert public_status["nodes"]["esp32_1"]["online"] is False
    assert public_status["server"]["active_day_files"][name]["valid"] is False
    assert "Required current-day" in public_status["server"]["last_sync_error"] or name in public_status["server"]["last_sync_error"]
    assert not (tmp_path / name).exists()
    assert list((tmp_path / "_quarantine" / "invalid_local_csv").glob("*.original"))



def test_stamp_sync_status_rebuilds_active_day_inventory_from_real_csv_bytes(tmp_path):
    import datetime as dt
    from sync_core import git_blob_sha

    now = dt.datetime(2026, 12, 23, 11, 30, tzinfo=dt.timezone.utc)  # 15:00 Tehran
    status = {
        "generated_at": "2026-12-23T10:00:00Z",
        "nodes": {"esp32_1": {"online": True}, "esp32_s3": {"online": True}},
        "server": {
            "active_day": "2026-12-23",
            "active_day_files": {"esp32_1_2026-12-23.csv": {"rows": 999, "sha256": "wrong", "valid": True}},
        },
    }
    csv1 = b"time,temperature,humidity\n14:59:40,22.0,31.0\n14:59:50,22.1,31.1\n"
    csv2 = b"time,temperature,humidity\n14:59:40,24.0,22.0\n"
    files = {
        "status.json": jsonlib.dumps(status).encode(),
        "esp32_1_2026-12-23.csv": csv1,
        "esp32_s3_2026-12-23.csv": csv2,
    }
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "test-token", clock_now=lambda: now)
    engine._stamp_sync_status(files, [], {"last_attempt_at": now.isoformat(), "last_success_at": now.isoformat()}, None)
    stamped = jsonlib.loads(files["status.json"])
    inventory = stamped["server"]["active_day_files"]
    assert inventory["esp32_1_2026-12-23.csv"]["rows"] == 2
    assert inventory["esp32_1_2026-12-23.csv"]["sha256"] == hashlib.sha256(csv1).hexdigest()
    assert inventory["esp32_1_2026-12-23.csv"]["size_bytes"] == len(csv1)
    assert inventory["esp32_s3_2026-12-23.csv"]["rows"] == 1
    assert inventory["esp32_s3_2026-12-23.csv"]["sha256"] == hashlib.sha256(csv2).hexdigest()
    assert "wrong" not in jsonlib.dumps(inventory)


def test_remote_current_day_csv_salvages_safe_rows_and_keeps_original(tmp_path):
    import datetime as dt

    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)  # 11:30 Tehran
    name = "esp32_s3_2026-12-23.csv"
    original = (
        b"time,temperature,humidity\n"
        b"11:00:00,25.0,22.0\n"
        b"12:00:00,25.1,22.1\n"
    )
    engine, fake = make_engine(tmp_path, {name: original}, clock_now=lambda: now)

    recovered = engine._remote_data_for(name, None, {"sha": git_blob_sha(original)}, None)

    assert recovered is not None
    assert parse_sensor_csv(recovered) == [{"time": "11:00:00", "temperature": 25.0, "humidity": 22.0}]
    backups = list((tmp_path / "_quarantine" / "remote_current_day_recovery").glob("*.original"))
    assert backups and backups[0].read_bytes() == original
    pending = engine._pending_remote_quarantine[name]
    assert pending["raw"] == original
    assert pending["delete_active"] is False
    assert name in fake.current_files()  # GitHub source remains unchanged until a verified commit succeeds.


def test_active_sync_retries_non_fast_forward_ref_conflict(tmp_path):
    name = "esp32_1_2026-12-18.csv"
    raw = b"time,temperature,humidity\n12:00:00,23.0,40.0\n"
    (tmp_path / name).write_bytes(raw)
    engine, fake = make_engine(tmp_path, {}, ref_conflicts_remaining=1)

    result = engine.sync_once(required_files=[name])

    assert result["ok"] is True
    assert result["verified_required_files"] == [name]
    assert fake.ref_conflicts_remaining == 0
    assert name in fake.current_files()



def test_full_audit_publishes_status_when_active_day_history_is_unavailable(tmp_path):
    import datetime as dt
    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    name = "esp32_s3_2026-12-23.csv"
    bad = b"time,temperature,humidity\n23:59:00,26.0,20.0\n"
    status = jsonlib.dumps({"generated_at": now.isoformat(), "nodes": {}, "server": {"active_day": "2026-12-23"}}).encode()
    (tmp_path / "status.json").write_bytes(status)
    engine, fake = make_engine(tmp_path, {name: bad}, clock_now=lambda: now)

    result = engine.sync_once(deep_audit=True, required_files=[name])

    assert result["ok"] is True
    assert result["partial"] is True
    assert result["snapshot_published"] is True
    assert result["missing_required_files"] == [name]
    assert "status.json" in fake.current_files()
    assert result["state"]["last_full_audit_error"]



def test_local_repair_merge_preserves_rows_appended_to_a_damaged_csv(tmp_path):
    import datetime as dt
    name = "esp32_1_2026-12-18.csv"
    damaged_with_late_append = (
        b"time,temperature,humidity\n"
        b"bad-row,xx,yy\n"
        b"12:00:00,23.0,40.0\n"
        b"12:00:10,23.1,40.1\n"
    )
    verified = b"time,temperature,humidity\n11:59:50,22.9,39.9\n"
    path = tmp_path / name
    path.write_bytes(damaged_with_late_append)
    now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "token", clock_now=lambda: now)

    engine._write_local_file(name, verified)

    times = [r["time"] for r in parse_sensor_csv(path.read_bytes())]
    assert times == ["11:59:50", "12:00:00", "12:00:10"]
    preserved = list((tmp_path / "_quarantine" / "invalid_before_merge").glob("*.original"))
    assert preserved and preserved[0].read_bytes() == damaged_with_late_append


def test_repair_reports_same_second_conflicts_without_changing_original_csv(tmp_path):
    import datetime as dt
    trusted_now = dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)
    name = "esp32_s3_2026-12-22.csv"
    original = (
        b"time,temperature,humidity\n"
        b"10:00:00,25.0,40.0\n"
        b"10:00:00,27.0,31.0\n"
        b"10:00:10,25.1,40.1\n"
    )
    path = tmp_path / name
    path.write_bytes(original)
    engine, _ = make_engine(tmp_path, {}, clock_now=lambda: trusted_now)

    report = engine.repair_local_store()

    assert report["conflicting_files"] == 1
    assert report["conflicting_timestamps"] == 1
    assert report["conflicting_rows"] == 2
    assert path.read_bytes() == original


def test_full_reconciliation_merges_different_status_json_without_self_name_error(tmp_path):
    import datetime as dt
    local_status = jsonlib.dumps({
        "generated_at": "2026-12-23T12:30:00Z",
        "nodes": {"local": True},
        "server": {"last_sync_error": "local"},
    }).encode("utf-8")
    remote_status = jsonlib.dumps({
        "generated_at": "2026-12-23T12:45:00Z",
        "nodes": {"remote": True},
        "server": {"last_sync_error": "remote"},
    }).encode("utf-8")
    (tmp_path / "status.json").write_bytes(local_status)
    now = dt.datetime(2026, 12, 23, 13, 0, tzinfo=dt.timezone.utc)
    engine, fake = make_engine(tmp_path, {"status.json": remote_status}, clock_now=lambda: now)

    result = engine.sync_once(deep_audit=True)

    assert result["ok"] is True
    published = jsonlib.loads(fake.current_files()["status.json"].decode("utf-8"))
    assert published["generated_at"] == "2026-12-23T13:00:00Z"
    assert published["nodes"] == {"remote": True}


def test_history_audit_ignores_only_volatile_active_day_and_json_differences(tmp_path):
    engine = GitHubSyncEngine(tmp_path, "test", "repo", "main", "token")
    required = ["esp32_1_2026-12-23.csv", "esp32_s3_2026-12-23.csv"]

    assert engine._history_audit_verified(
        required + ["status.json", "outage_schedule.json"],
        required,
        {},
        [],
    )
    assert not engine._history_audit_verified(
        required + ["esp32_1_2026-12-22.csv"],
        required,
        {},
        [],
    )
    assert not engine._history_audit_verified(required, required, {"bad.csv": "invalid"}, [])
    assert not engine._history_audit_verified(required, required, {}, ["esp32_s3_2026-12-23.csv"])

    engine._pending_remote_quarantine["esp32_1_2026-12-20.csv"] = {"remote_sha": "sha"}
    assert not engine._history_audit_verified(required, required, {}, [])


def test_full_audit_marker_survives_branch_conflict_when_historical_data_matches(tmp_path):
    import datetime as dt

    now = dt.datetime(2026, 12, 23, 13, 0, tzinfo=dt.timezone.utc)
    active_date = "2026-12-23"
    historical_name = "esp32_1_2026-12-22.csv"
    active_names = [
        f"esp32_1_{active_date}.csv",
        f"esp32_s3_{active_date}.csv",
    ]
    historical = b"time,temperature,humidity\n12:00:00,22.0,40.0\n"
    old_active = b"time,temperature,humidity\n12:00:00,23.0,41.0\n"
    new_active = b"time,temperature,humidity\n12:00:00,23.0,41.0\n12:00:10,23.1,41.1\n"
    old_status = jsonlib.dumps({
        "generated_at": "2026-12-23T12:59:00Z",
        "nodes": {},
        "server": {},
    }).encode()
    local_status = jsonlib.dumps({
        "generated_at": "2026-12-23T13:00:00Z",
        "nodes": {},
        "server": {},
    }).encode()
    remote = {
        historical_name: historical,
        active_names[0]: old_active,
        active_names[1]: old_active,
        "status.json": old_status,
    }
    engine, fake = make_engine(
        tmp_path, remote, clock_now=lambda: now, ref_conflicts_remaining=3
    )
    (tmp_path / historical_name).write_bytes(historical)
    (tmp_path / active_names[0]).write_bytes(new_active)
    (tmp_path / active_names[1]).write_bytes(new_active)
    (tmp_path / "status.json").write_bytes(local_status)

    result = engine.sync_once(deep_audit=True, required_files=active_names)

    assert result["ok"] is False  # publication was rejected by the simulated branch race
    state = engine.status()
    assert state["last_full_audit_at"] is not None
    assert state["state_recovery_required"] is False
    assert state.get("last_full_audit_error") is None


def test_write_local_file_preserves_byte_identical_csv_without_numeric_reserialization(tmp_path):
    import datetime as dt

    now = dt.datetime(2026, 12, 24, 0, 0, tzinfo=dt.timezone.utc)
    name = "esp32_1_2026-12-23.csv"
    original = b"time,temperature,humidity\n12:00:00,22.0,40.0\n"
    path = tmp_path / name
    path.write_bytes(original)
    engine = GitHubSyncEngine(
        tmp_path, "test", "repo", "main", "token", clock_now=lambda: now
    )

    wrote = engine._write_local_file(name, original)

    assert wrote is False
    assert path.read_bytes() == original
