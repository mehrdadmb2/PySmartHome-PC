## 5.2.1 - 2026-12-24

- Fixed the integrity scheduler that forced an expensive full-history scan on every process start, even when a successful audit marker was still within seven days.
- A missing/invalid audit marker, explicit recovery flag, incomplete active-day data, or an expired seven-day interval still triggers a full audit immediately.
- A successful historical content verification is now persisted before the Git ref update when only volatile active-day CSVs or public JSON snapshots differ. A concurrent GitHub Actions/ref conflict therefore does not cause the same 290-file historical scan to repeat every five minutes.
- The regular five-minute worker remains limited to active-day CSVs and `status.json`; it does not enumerate historical files.
- Remote inventory logging now separates active managed files from quarantined originals, so quarantine entries are not mistaken for data drift.
- Byte-identical CSVs now return before merge/serialization, preventing formatting-only rewrites such as `22.0` becoming `22.00` and causing false historical diffs.
- Added regression tests for seven-day scheduling, recovery overrides, verified-history marker persistence across a simulated branch conflict, and byte-identical CSV preservation.

## 5.2.0 - 2026-12-23

- Full reconciliation preserves exact invalid/future-dated GitHub sensor CSV bytes in `data/_quarantine/` before repairing or isolating the active path.
- If a valid local/manifest backup exists, the invalid remote bytes are quarantined and the active path is atomically replaced with verified data. If no verified backup exists, only that invalid sensor CSV is removed from active history after SHA verification.
- Current-day CSV salvage also schedules a remote quarantine copy, so the exact pre-repair GitHub blob is retained. A changed remote SHA is never overwritten or deleted.
- Full-sync manifest is rebuilt without rejected future-date entries; future files are excluded from active history, not destroyed.
- Active-day inventory (`rows`, SHA-256, byte size and validity) is recalculated from actual CSV bytes whenever `status.json` is stamped.
- Local sync-state loader detects and clears future-dated success/audit markers using trusted server time.
- Repository source audit ignores optional `EXTERNAL_PATCHES/` overlays and generated `market/*.json` snapshots to prevent false-positive drift.
- Local-only sync/cache state files are added to `.gitignore`.
- Added regression coverage for future/invalid remote-file quarantine, verified local replacement, SHA preservation, state-marker recovery and audit exclusions.

## 5.1.2 - 2026-12-23

- Fixed GitHub Pages refresh failure caused by reassigning a `const` freshness message.
- Added a fail-safe freshness wrapper so a diagnostic exception cannot prevent valid sensor nodes from rendering.
- Bumped the app script URL and service-worker cache namespace to invalidate stale browser assets.
- Added a Node.js regression test for public snapshot freshness and its safe fallback; CI runs the test.

## 5.1.1 - 2026-12-23

- Run an immediate trusted-time data recovery pass at startup; the recurring seven-day audit is no longer a gate for repair.
- Preserve every suspect original CSV byte-for-byte in `data/_quarantine/` before repair or isolation; keep quarantine out of GitHub data sync.
- Quarantine future-dated daily files and future-time rows instead of retimestamping or silently publishing them.
- Salvage valid CSV rows from malformed files, atomically rewrite the active file, and retain the original with a SHA-256 metadata record.
- Publish `status.json` even when one active-day CSV has no trustworthy copy; report partial history rather than blocking the public dashboard.
- Retry active-day GitHub ref updates after HTTP 409/422 non-fast-forward conflicts.
- Revalidate the current-day CSV even when its manifest SHA/size cache matches.
- Make GitHub Pages refuse to chart active-day CSVs explicitly marked invalid or missing by the trusted server snapshot.
- Retry failed full-history reconciliation after five minutes instead of waiting seven days.
- Expose automatic recovery state and incomplete-history warnings in health diagnostics.
- Report conflicting same-second sensor readings during the immediate history scan; preserve ambiguous rows unchanged instead of deleting or averaging them.

## 5.0.0 - 2026-12-23

### Sensor correctness and failure isolation
- Keep current API readings authoritative for the room's large live temperature/humidity cards; CSV history is now used only for chart and historical statistics.
- Enforce each board's firmware `node` identity (`esp32_hub` / `esp32_s3`) and reject invalid or older-than-30-second `sensor_age_ms` samples before state updates or archival.
- Separate live sensor health from data archival health. Disk/CSV errors no longer discard a valid live reading or mark a reachable sensor offline; the UI surfaces an explicit not-archived state and the storage error.

### Trusted time and integrity
- Add a multi-source HTTPS Date quorum clock (minimum two agreeing sources), anchored to monotonic time and refreshed every five minutes. Timestamped CSV writes, status publishing, market freshness checks, and weekly audits pause when the clock is not trusted.
- Preserve monotonic UTC across resynchronization so an upstream Date header correction cannot move an established clock backwards. A verified anchor enters a bounded 24-hour holdover during network outages.
- Validate managed CSV file dates and current-day sample times against injected trusted UTC. Future-dated files are rejected and identified by the integrity checks.
- Add a weekly read-only source-tree audit against GitHub's recursive tree API. It reports path/hash drift but never automatically replaces local source files; credentials and runtime data are excluded.

### UI and release safety
- Keep the framework-free JavaScript/CSS architecture and introduce React Bits-inspired aurora motion, pointer spotlight, richer glass surfaces, responsive state chips, accessible focus and reduced-motion support.
- Keep live values, historical analytics, timestamp trust, and archive state visually distinct. Public static Pages explicitly marks its browser clock as unverified because it cannot query the private home server.
- Exclude local runtime data, secrets, logs, caches and temporary artifacts from the upgrade archive. Add Persian 5.0.0 migration instructions.

### Validation
- Add regression tests for HTTPS time quorum, holdover expiry, backward-clock protection, source-tree drift reporting, future-dated telemetry, board identity, stale firmware samples, and live readings during storage/time faults.

## 4.9.0 - 2026-12-19

- Simplified routine server logging. Startup details remain available at launch; the live stream now prioritizes sensor readings, one concise GitHub sync result, market values, and per-board price delivery. Routine sync internals and long traceback noise are removed from the live console.
- Added local component-health diagnostics for both sensors, sync status and counts, weekly history audit, storage, market worker/cache, each market mirror, GitHub Actions workflow/failed step, and per-ESP32 market delivery values/timestamps.
- Added GitHub Pages public diagnostics for sensor snapshot age, PC-to-repository publish evidence, all four market artifacts and their consistency, source freshness, and latest Actions status. Local-only runtime and LAN delivery are clearly labeled not observable.
- Fixed stale price classification: structurally valid compact snapshots with old upstream timestamps are accepted as stale, stored and served as last-known values (HTTP 200), not rejected as failed downloads. Actual network/JSON/schema failures remain errors.
- Added per-board counters and timestamps for requests, successful/stale deliveries, last values served, and failures.
- Kept the weekly full-history reconciliation and five-minute sensor sync cadence unchanged.

## 4.8.0 - 2026-12-19

### Fundamental sync isolation
- Replace recursive five-minute reconciliation with a strict active-day transaction. Normal sync reads only today's existing ESP32 CSVs, `status.json`, and the manifest; historical CSV contents and paths are not enumerated, fetched, hashed, parsed, merged, or rewritten.
- Use shallow repository-root tree access plus per-file Contents API lookups for the selected targets; commit only those active-day files and the manifest while preserving the existing `data/` subtree.
- Preserve historical manifest entries verbatim and update only entries for the files in the active-day scope.
- Run a full two-way local/GitHub history reconciliation once every seven days; when credentials are absent, fall back to a local offline audit. Change the repository recovery Action from daily to weekly. Manual `workflow_dispatch` remains available.
- Add regression coverage proving an ordinary five-minute sync never invokes full-history scanning and leaves historical files untouched.

## 4.7.0 - 2026-12-18

### Sensor and GitHub reliability
- Increase PC sensor polling cadence to 10 seconds and reflect the interval consistently in diagnostics, dashboard labels, and startup logs.
- Make GitHub sync startup and each reconciliation stage visible in the server event stream; keep the worker alive if an unexpected preflight error occurs.
- Log managed-file reconciliation progress and explicitly verify current-day sensor CSV paths in the final GitHub commit before advancing `last_success_at`.
- Publish a `publish_attempt_at` marker inside `status.json`; when it appears on GitHub Pages, it represents a repository transaction that actually included that marker.
- Reject future-dated `status.json` snapshots (more than one minute ahead) so stale clock-skewed remote status cannot override the latest local snapshot.
- Retain the previous successful-sync timestamp whenever a required-file verification fails.

### GitHub Pages and observability
- Show age since the last confirmed publish marker and age of the latest sensor sample independently; future/missing timestamps are never treated as fresh.
- Add unique query keys to public JSON/CSV reads and bump the service-worker shell cache version to 4.7.0.
- Log each ESP32 market request, including HTTP 503 when no cache is available and warnings when stale market values are served.
- Refine market-event counters so periodic market-provider refreshes are not confused with ESP32 price-fetch requests.

## 4.4.0 - 2026-12-18

### Runtime reliability
- Split sensor collection and GitHub reconciliation into independent background workers. A slow or large historical sync can no longer delay five-second sensor polling.
- Enforce a five-second sensor sample cadence and a five-minute GitHub sync cadence, independent of stale `.env` interval values.
- Run a local, offline-safe integrity audit of every managed CSV/JSON file and the manifest every 24 hours, independently of GitHub credentials. On a first install without a prior audit marker, the initial full audit is scheduled 24 hours after startup to avoid a heavy startup scan.
- Keep CSV snapshots and atomic merges synchronized with the sensor writer lock; reconciliation re-reads the latest on-disk file before replacing it, preserving samples appended while a GitHub request is in flight.
- Move historical manifest-baseline merge messages to DEBUG and emit an aggregated sync result instead of flooding the normal server console with one warning per historic file.
- Fix sync-state ownership so a second/manual sync request cannot clear the running indicator of an already active sync worker.

### Dashboard and observability
- Rebuild the dashboard shell with a premium dark glass workspace, persistent sidebar navigation, responsive mobile navigation, global section search, and status-focused cards inspired by the supplied design references.
- Add a live Server & Logs workspace with runtime metrics, service health, file inventory, audit countdown, sync duration, level/category filtering, pause/resume, and clear-view controls.
- Add bounded structured server logs through the local `/api/logs` endpoint. Successful sensor readings and poll failures appear in the console as they happen.
- Refresh dashboard telemetry every five seconds and diagnostics/logs independently. The public GitHub Pages mirror clearly indicates that live server logs are local-only.

### Validation
- Added regression coverage for concurrent sensor appends during GitHub sync, full-audit validation/persistence, and local auditing without GitHub credentials.

## 4.3.0 - 2026-12-18

### Reliability and runtime
- Locked market provider refreshes to one attempt every 300 seconds, including failure cycles, to avoid rapid retry bursts and rate-limit pressure.
- Prefer the raw GitHub snapshot endpoint before the GitHub Contents API and CDN fallbacks.
- Poll ESP32 nodes concurrently with independent HTTP sessions so a slow node does not delay the other node's readings.
- Use one shared HTTP runtime for CLI and desktop mode; Waitress is the production WSGI server.
- Added a Windows smart launcher that checks for an existing healthy server, creates the virtual environment, installs or updates dependencies only when required, and starts the server.
- Added optional Startup-folder shortcut installation and removal scripts.

### Dashboard
- Added a market proxy monitor with USD, 18K gold, cache age, source, and next-refresh countdown.
- Added clearer GitHub sync states and last-operation diagnostics.
- Refined the default dark visual system with richer glass surfaces, depth, typography, responsive cards, and restrained motion.

### Security
- The bundled `config.txt` secret file is intentionally excluded from release archives. Keep your local token file private and never upload it to GitHub.

## 4.2.1 - 2026-12-18

- GitHub authentication failures (401/403) are now classified separately, shown clearly in the dashboard, and paused until credentials are rotated; sensor polling continues.
- Market freshness tests now use current timestamps and retain explicit coverage that stale source data is marked stale.
- UI touch targets and focus states are more accessible; transitions prioritize compositor-friendly properties and respect reduced-motion preferences.

## 4.2.0 - 2026-12-18

### Added
- Conflict-safe two-way reconciliation for the complete daily sensor CSV history, `status.json`, and `outage_schedule.json`.
- Append-only CSV union/duplicate removal, validation, SHA-256 manifest, Git-blob recovery references, and a single atomic Git commit for each reconciliation batch.
- Automatic retries with bounded exponential backoff; sensor polling continues while GitHub is unavailable. All missed local dates are re-scanned and uploaded after connectivity returns.
- Daily GitHub Actions integrity job (`reconcile-data.yml`) with manual dispatch. It validates repository files and restores deleted, invalid, or truncated files from verified Git history.
- Manifest-backed hash/row-count caching avoids repeatedly parsing unchanged historical CSVs; changed files always receive full validation.
- Local sync diagnostics endpoint, manual reconciliation control, and dashboard state panel.
- Lightweight weather-sky visual system, responsive glass surfaces, refreshed SVG brand/node/weather assets, and reduced-motion support.

### Reliability rules
- Valid local and remote CSV rows are unioned; a valid remote backup is never deleted. Only a future-dated active filename can be removed, and only after its exact bytes and SHA are preserved in GitHub quarantine within the same commit.
- A manifest records byte hashes, Git blob IDs, sizes, and row counts. It lets the system identify silent truncation and recover the last verified revision.
- GitHub Actions can repair repository history but cannot reach a PC behind a home router/NAT. The local PC service performs the complementary download/upload reconciliation whenever it is online.
- A file that has never been backed up and is lost from every copy cannot be reconstructed; enable the token and wait for the first successful full sync.

### Validation
- Added deterministic tests for sync merging, remote-only download, local-only upload, manifest recovery, deleted-file recovery, and valid-but-truncated CSV restoration.

## 4.1.2 - 2026-11-24

- Fixed market-source URLs: use the exact GitHub Contents API file endpoint first, followed by the raw file, jsDelivr, and ArzPulse source endpoints.
- Removed the invalid PySmartHome GitHub Pages fallback for the repository-root `market/` folder; the `/tree/main/market` page is documented as HTML, not a JSON feed.
- Seed the first-run market cache from the checked-in `market/esp32.json`; the PC can serve the last bundled snapshot immediately while online refresh retries.
- Added GitHub Contents API Base64-envelope decoding and a PC-only emergency extractor for ArzPulse's `dollarPrice` and `gold18K` fields.
- Enabled LAN binding by default for the ESP32 hardware profile, including automatic migration from an old loopback `.env`; loopback-only mode remains available with `PYSMART_HOME_LAN_ACCESS=0`.
- Added source diagnostics, slower five-minute PC refresh aligned with Actions, GitHub token reuse for API reads, and a Private/LocalSubnet-only Windows Firewall helper.
- Added retry/rebase protection when the market Action pushes while sensor-data sync is also publishing to `main`.
- Disabled duplicate automatic firmware compilation in the standalone workflow; the ordered main CI remains the automatic compile gate.

## 4.1.1 - 2026-11-24

- Fixed Arduino sketch prototype-order compilation by moving `MarketState` into per-board headers.
- Added persistent last-known-good market cache and automatic restoration after PC service restart.
- Added primary/fallback market snapshot origins, bounded timeouts, exponential retry backoff, and source-age stale flags.
- Reworked GitHub Actions into an ordered pipeline: Python quality checks → both firmware builds → market refresh after successful CI; scheduled market refresh remains every five minutes.
- Added workflow concurrency controls and compact payload validation before publishing.

# Changelog

## 4.1.0 — 2026-11-24

### Added
- Five-minute GitHub Actions market updater with manual workflow dispatch.
- Categorized USD and 18K gold JSON snapshots plus a compact ESP32-only payload.
- Market snapshot validation tests and separate ESP32 / ESP32-S3 Arduino CLI compile workflow.

### Improved
- Moved IRR-to-Toman conversion and large-source JSON processing from both microcontrollers to GitHub Actions.
- Added a PC-side market cache/proxy and changed both ESP32s to local HTTP, removing TLS/GitHub network requests from the microcontrollers.
- Kept market fetching in a low-priority FreeRTOS task, outside the sensor/display loop.
- Replaced the large filtered dynamic JSON document with a small fixed-size static document.
- Added market snapshot timestamp tracking, stale detection, bounded retries, I²C timeout configuration, and heap/reset diagnostics.
- Replaced embedded Wi-Fi credentials with safe local placeholders in both sketches.

### Preserved
- Existing Python dashboard, local API contract, CSV history, hardware pin mapping, static node IP addresses, and board display layouts.

## 4.0.0 — 2026-10-20

### Added
- Installable PWA manifest and service worker for app-shell caching and previously fetched static data.
- GitHub Page Insights SDK integration restricted to the public GitHub Pages host.
- Complete local data-file manager UI and restricted CSV upload/download/delete APIs.
- API diagnostics endpoint and remote write protection using an optional admin key.
- Optional pywebview desktop launcher and Windows packaging/setup scripts.
- Automated Python tests and GitHub Actions CI workflow.
- Ten-theme selector and full theme cycling control.

### Improved
- Safer local-only default bind address and bounded, defensive environment-variable parsing.
- Local `.env` and `config.txt` token support without placing secrets in client code.
- CSV validation, upload size limits, atomic upload replacement, and explicit overwrite confirmation.
- GitHub Contents API sync skips a write when a remote file has not changed.
- Sensor firmware reports an unavailable sensor before the first valid reading and retries Wi-Fi.
- Documentation describes current endpoints and deployment modes, security, parts list, firmware, tests, and troubleshooting.

### Security note
Any credential that appeared in an earlier public commit should be rotated/revoked. Replacing a file in this release does not erase earlier Git history.
