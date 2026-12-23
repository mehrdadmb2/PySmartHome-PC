## Version 4.2.1 — GitHub credential diagnostics and CI fixes

- Classifies GitHub 401 authentication and 403 permission failures separately; the dashboard now explains the corrective action and the worker pauses repeated auth retries while sensor polling continues.
- Exposes the non-secret credential source (`process environment`, project `.env`, or `config.txt`) to help identify environment-variable overrides.
- Fixes market test fixtures that incorrectly assumed a November 24 timestamp was still fresh in December, while adding an explicit stale-data regression test.
- Tightens touch target sizes, keyboard focus feedback, and compositor-friendly UI transitions using the supplied UI/UX and animation skill references.
- Removes the local `config.txt` from the distributable package.

# PySmartHome-PC — Release and Migration Notes

## Version 4.2.0 — Two-way data reconciliation and weather UI

### Main changes
- Complete-history local/GitHub sync for all daily sensor CSVs, status data and outage schedules.
- Append-only CSV union, de-duplication, SHA-256 integrity manifest and Git blob recovery references.
- Changed data files and the manifest are published in one atomic Git commit; branch races and transient network failures are retried.
- Daily/manual GitHub Action validates the repository and restores deleted, invalid, or truncated files from Git history, even if the current manifest is missing.
- Local API status/manual-run controls and a synchronization panel in the dashboard.
- Weather-inspired sky layers, custom SVG logo/node/weather art, responsive surfaces, mobile refinements and reduced-motion behavior.

### Upgrade steps
1. Back up the entire existing project and the local `data/` folder.
2. Extract this ZIP over a clean project directory. Keep your local `config.txt` and `.env` outside the ZIP; the distribution intentionally does not include credentials. Restore them locally or configure `PYSMART_GITHUB_TOKEN`.
3. Install dependencies with `setup_windows.bat`, then run `start_server.bat`.
4. Configure a fine-grained GitHub token restricted to `mehrdadmb2/PySmartHome-PC` with **Contents: Read and write** permission. Never put it in `app.js`, the Pages frontend, or a tracked file.
5. In GitHub, enable **Settings → Actions → General → Workflow permissions → Read and write permissions** so the scheduled repair Action can commit restored data.
6. Push the updated files, open **Actions → Daily data integrity and recovery**, and run it manually once. Verify the run succeeds and that `data/sync_manifest.json` is present.
7. On the local PC, open `http://127.0.0.1:5000/api/sync/status`, then run **Reconcile now** from the dashboard or wait for the background publish interval.

### Network and recovery boundary
GitHub Actions cannot directly reach a private PC behind a home router/NAT. The scheduled job repairs the GitHub copy from repository history; the local service repairs the PC copy from GitHub and publishes every local day that was missed during an outage. A file that was never backed up and is lost from every copy cannot be reconstructed.

### Validation status for this source bundle
- Python byte-compilation passed for server, sync engine, shared validators, scripts and tests.
- 32 tests passed when excluding the Flask API integration module; the targeted sync/recovery group passed all 24 tests. The local manifest cache reduced a full 1.96-million-row manifest rebuild from about 20 seconds to about 1.3 seconds in the editing environment.
- JavaScript syntax checks passed for the dashboard, background, analytics loader and service worker.
- Full Flask integration tests could not run in this editing environment because Flask is not installed and package-index access is unavailable. The CI workflow installs declared requirements and runs them.
- Firmware compilation and physical-board testing were not performed here; GitHub Actions contains the Arduino compile checks and real hardware still requires a device test.

---

# PySmartHome-PC 4.1.0 — Market pipeline and firmware recovery

## Upgrade from 4.0.0

1. Back up your repository and local `data/` directory.
2. Replace the project files with the 4.1.0 source bundle. Keep your local `config.txt` and do not commit it; `.gitignore` now excludes it.
3. Open both board sketches under `Board-Code/esp32_hub/` and `Board-Code/esp32_s3/`. Enter your own 2.4 GHz Wi-Fi SSID and password into each local sketch before compiling. Those values are intentionally placeholders in the distributed source.
4. In GitHub, enable **Settings → Actions → General → Workflow permissions → Read and write permissions**.
5. Push the updated repository to `main`, then run **Actions → Update compact market snapshot → Run workflow** once. Verify that `market/esp32.json`, `market/currencies/usd.json`, and `market/metals/gold_18k_1g.json` appear.
6. On the PC, copy `.env.example` to `.env`, set `PYSMART_HOME_HOST=0.0.0.0`, restart the server, and allow inbound TCP 5000 on the trusted Windows Private network. Find the PC IPv4 address using `ipconfig`.
7. In both sketches, replace `192.168.1.100` in `MARKET_SNAPSHOT_URL` with the PC IPv4 address. Verify `http://<PC-LAN-IP>:5000/api/market` returns the compact JSON from another LAN device.
8. Install ArduinoJson **6.21.5** and the existing Adafruit/DHT libraries, compile and upload the Hub and S3 sketches, then open Serial Monitor at 115200 baud.
9. Check PC `/api/health` for `market_proxy_ready: true`; check each board's `/api/health` for `price_http: 200`, `price_error: "OK"`, a non-empty `price_updated_at`, and stable free-heap values across repeated refreshes.

## Architecture change

The boards no longer download ArzPulse's large `docs/data/latest.json` file, contact GitHub, perform TLS, or divide IRR prices by ten. GitHub Actions performs source parsing, validation, stale checking, category separation, and IRR-to-Toman conversion. The PC fetches and validates only the fixed, compact `market/esp32.json` file and exposes it on `/api/market` over local HTTP. The boards read that local endpoint in a low-priority FreeRTOS task separated from the sensor/display loop, with bounded timeouts and retries.

The Python dashboard/server, existing sensor endpoints, CSV history format, node IP addresses, and hardware pin assignments remain unchanged.

## If the board still locks up

Market fetching is now plain HTTP to the PC, performed in a background task; no HTTPS/TLS is run on the microcontroller. This prevents the market HTTP request from directly blocking `loop()`, but it cannot fix a weak USB cable, unstable 5 V source, shorted peripheral, faulty reset circuit, or defective board. First test the board with only USB power, then reconnect the DHT22 and OLED separately. If RESET does not recover the board, investigate the supply/reset hardware before changing the market code again.

## Validation note

Python and JSON pipeline tests can be run locally with `python -m pytest -q`. The repository also includes GitHub Actions workflows that compile both sketches with Arduino CLI; successful CI compilation is not a substitute for testing the firmware on the actual board and power supply.
