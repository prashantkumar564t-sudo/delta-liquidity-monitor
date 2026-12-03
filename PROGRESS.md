# Delta Liquidity Monitor — Engineering Progress Log (PROGRESS)

## Milestone 2026-11-29: Unified 1-Minute Architecture & 24/7 Deployment

### 1. Context & Motivation
* The legacy 5-second collector (`options_microstructure.db` on Termux) accumulated **13.05 GB** across **44,220,124 rows** over 13 days of dual-window collection.
* High polling velocity (12 snapshots/min across all strikes) created massive storage bloat on mobile flash storage (~260 bytes uncompressed SQLite/row).
* Full cold point-in-time snapshot with merged WAL was successfully captured and uploaded to Google Drive as `termux_options_microstructure_20261129.tar.gz` (4.49 GB, 65.6% reduction).
* Both legacy 5-second daemons (`options_radar` and `cosmic_monitor`) were gracefully terminated and crontab entries disabled.

### 2. Implementations Completed Today
1. **`src/delta_1m_unified_collector.py` (v2.0):**
   - Standardized options underlyings to strictly 3 assets: `BTC`, `ETH`, `XAUT` (excluding `PAXG`).
   - Expanded collection to ALL active expiries (`0-DTE`, `1-DTE`, `2-DTE`, `WEEKLY`, `MONTHLY`) and ALL active strikes (~1,004 options/snapshot).
   - Unified 26-column schema: added `spot_1m_change_pct`, `volume_24h`, `oi`, `bid_slippage_pct`, `ltp_mark_spike_pct`, `quote_changed`, `atm_strike`, and `strike_offset`.
   - Built-in SQLite backward-compatible auto-migration to cleanly upgrade existing tables without dropping historical rows.
   - Drift-corrected 60.0s interval scheduling with Termux battery protection and dynamic throttling.

2. **`scripts/export_1m_parquet.py`:**
   - Space-optimized DuckDB 2.0 exporter utilizing maximum ZSTD compression (`COMPRESSION_LEVEL 19`).
   - Physical sort order (`ORDER BY underlying, expiry_date, strike, timestamp_us`) achieving **51.4 bytes / row** (98.5% smaller than raw SQLite).

3. **`scripts/sync_termux_to_drive.py`:**
   - Watermark-driven incremental synchronization engine (`data/termux_sync_state.json`).
   - Extracts only new delta slices over SSH, converts to ZSTD-19 Parquet, uploads to `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/`, and verifies integrity via `rclone check`.

4. **Live Verification & Production Deployment:**
   - Local 2-tick dry run verified on Windows laptop: 2,008 rows exported to 103 KB Parquet (0 errors).
   - Remote script deployed to Termux (`~/server/apps/delta_1m_unified_collector.py`).
   - Launched persistent tmux daemon `delta_1m_247` on Termux.
   - Verified live execution across consecutive 60s ticks (opts=1008, perps=4, err=0, RSS=37MB, 46GB disk free).
   - Cleaned up Termux crontab: commented out `cosmic_monitor` triggers to prevent duplicate collection.

5. **GitHub Actions 4-Shift Dispatcher (Extended 5-Hour Shifts, 20h/day):**
   - Configured `.github/workflows/delta_1m_4shift_collector.yml` with hardcoded `schedule: cron` removed to eliminate delayed runs or unwanted cloud overruns.
   - Wired to pure `workflow_dispatch` accepting `duration_minutes` (default: 300 min / 5 hours) and `shift_name` inputs, aligning with Google Apps Script time-driven dispatchers.
   - Public repository status verified: provides unlimited GitHub Actions runner minutes.
   - Configured `timeout-minutes: 350`, providing 300 minutes collection + 50 minutes graceful buffer for Parquet export, `rclone` upload, and Telegram notification (safely under GitHub's 360-min limit).
   - Verified repository secrets: `RCLONE_CONFIG_B64`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
   - Refactored `gas_trigger/Code.gs` matching reference 4-shift pattern (`triggerShift0530Ist`, `triggerShift1130Ist`, `triggerShift1700Ist`, `triggerShift2330Ist`, `setupFourShiftTriggers()`, `testSmokeDispatch()`) with `DEFAULT_SHIFT_DURATION = "300"`.
   - Pushed to Google Apps Script (`12zGbcCEdWi-wyxKpxNH9bCfC661s_7HRkLepKUU25V_VKXIeMcwHzu_M`) via `clasp push -f`.
   - Successfully verified live end-to-end smoke dispatch (`46290499792`, 2 min): exported Parquet to `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified_GHA/` and sent Telegram alert.

6. **First Live Termux-to-Drive Sync & Windows Automation:**
   - Executed live incremental sync: extracted 203,360 rows from Termux, converted to max-ZSTD Parquet via DuckDB (`delta_1m_options_20261129_2149_IST.parquet` 7.718 MB, **38.9 bytes/row**).
   - Synced to `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/` and verified with `rclone check`.
   - Created hotspot-safe PowerShell wrapper `scripts/run_termux_sync.ps1` with 3-second TCP reachability probe.
   - Registered Windows Scheduled Task `Delta_Termux_1m_Parquet_Sync` running every 6 hours with `StartWhenAvailable: true`. Test-trigger verified with `LastTaskResult: 0`.
   - Google Drive quota verified: Total `5.0 TiB`, Used `5.94 GiB`, Free `4.994 TiB`.

7. **Automated Zero-Disk Google Drive Quality Auditor (`DeltaChainMonitor_15m`):**
   - Replicated the proven architecture from `delta-demo-chain-preserver`: `scripts/watch_drive_15m.py` and `scripts/check_drive_shifts.py`.
   - Dual-folder monitoring: tracks both `1m_Unified_GHA/` (cloud shifts) and `1m_Unified/` (Termux syncs) via `rclone lsjson`.
   - Temporary download to `%TEMP%\delta_chain_monitor_tmp\` with in-memory DuckDB validation (schema, row counts, distinct minutes, underlying splits, duplicate checks, and critical null checks).
   - Immediate zero-disk cleanup: unlinks local temporary `.parquet` files and removes empty temp directory upon verification.
   - Upgraded `scripts/sync_termux_to_drive.py` to auto-clean local `exports/*.parquet` files once verified identical on Drive.
   - Registered silent Windows Scheduled Task `DeltaChainMonitor_15m` running every 15 minutes (`PT15M`) with `pythonw.exe` (`StartWhenAvailable: true`, on-battery execution enabled).
   - Initial live audit verified all 8 existing remote files with 100% `PASS` status.

8. **14.01 GB Legacy DB Downsampled to 1-Minute ZSTD-19 Parquet & Termux Storage Reclaimed:**
   - Downsampled all **44,220,124** raw 5-second tick snapshots from `options_microstructure.db` into **4,636,136** clean 1-minute intervals (1 row per symbol per minute via `timestamp_us // 60000000` windowing) across 13 days (`2026-11-17` to `2026-11-29`).
   - Achieved **58.8x compression ratio** (from 14.01 GB raw SQLite down to **227.30 MB** consolidated ZSTD-19 Parquet, **51.4 bytes/row**).
   - Exported both 13 daily partitioned files (`delta_1m_options_backfill_YYYYMMDD_IST.parquet`) and 1 master consolidated file (`delta_1m_options_backfill_20261117_20261129_IST.parquet`).
   - DuckDB integrity verified: 0 duplicate `(symbol, minute)` keys, 0 corrupt footers, and continuous date range coverage (`2026-11-17 15:49:31` -> `2026-11-29 17:16:38 IST`).
   - Uploaded to `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/` and verified with `rclone check --one-way --size-only` (14 matching files, 0 differences).
   - Reclaimed 14.01 GB disk space on Termux: `/data` storage freed from 59 GB used down to **46 GB used (59 GB available)**.
   - Preserved all code, configs, and active daemons (`delta_1m_247` untouched and healthy).
   - Cleaned temporary laptop staging `D:\00_WORKSPACE\_TEMP_DOWNSAMPLE\` (0 temporary bytes remaining).

---

### System Status: All Production Milestones Complete & Automated
- **Termux 24/7:** Active in tmux `delta_1m_247` (60s tick loop, opts=1008, perps=4, err=0).
- **Windows Laptop (Sync):** `Delta_Termux_1m_Parquet_Sync` automatically syncs Termux SQLite to Drive Parquet every 6 hours with local cleanup.
- **Windows Laptop (Audit):** `DeltaChainMonitor_15m` automatically audits newly uploaded Drive files every 15 minutes with zero disk footprint.
- **GitHub Actions:** Cloud 4-shift collector configured for 20h/day capture (4 × 5h shifts) via Google Apps Script.

---

## Milestone 2026-12-03: 24/7 Reliability & `:00s` Cadence Hardening (Forensic RCA + Fix)

### 1. Forensic Audit Findings (48h Window)
- **Data Completeness:** `2,115` health ticks collected out of `2,880` expected (`264` gaps `> 65s`, `~808` missed minutes), plus `4` duplicate minute-bucket rows in `perp_l2_1m`.
- **Timing Drift:** Only `55.8%` of ticks fired within `±2s` of `:00s` (`p50=1.45s`, `p90=14.16s`, `p99=53.93s`).
- **Root Causes:**
  1. Repeated `SIGTERM` (`exit 143`) kills (`29` occurrences in `~18h` in `watchdog.log`) from Android OS/power management while discharging, compounded by `start_server.sh` racing `watchdog_delta.sh`'s 5s restart window.
  2. Single long `time.sleep()` stretching under Android Doze suspend (`termux-wake-lock` was only called on recovery).
  3. DNS resolution failures (`socket.gaierror: Errno 7`) after restarts blocking `~107s` across 5 endpoints × 3 retries.

### 2. Minimal-Diff Fixes Applied & Verified
1. **`src/delta_1m_unified_collector.py` (synced byte-for-byte to Termux `~/server/apps/delta_1m_unified_collector.py`):**
   - Added chunked deadline sleep (`sleep_until_deadline` in `≤1.0s` chunks) to snap tightly to `:00s`.
   - Added strict UTC-minute idempotency (`should_skip_duplicate_minute`) to prevent duplicate rows within the same minute bucket.
   - Added `SIGTERM` signal handler logging exact IST/UTC timestamps and state before clean exit.
   - Added DNS `socket.gaierror` fast-abort (`is_dns_error`) in `http_get_json` and `run_collector` to skip unreachable network cycles in `< 1s`.
2. **Termux `~/server/start_server.sh`:**
   - Executed `termux-wake-lock` unconditionally on every run.
   - Added `watchdog_delta.sh` check to `delta_1m_247` liveness guard so 2-minute cron does not kill/recreate tmux during the 5s restart window.
3. **Tests & Live Verification:**
   - Added `tests/test_delta_1m_unified_collector.py` (4 new tests); `uv run ruff check` passed and `uv run --with pytest pytest` passed (`50 passed, 2 subtests passed`).
   - Live Termux verification (`14:27:00`, `14:28:00`, `14:29:00 IST`) confirmed exact **`00.00s`** second offset across 3 consecutive ticks (`opts=1129`, `perp=4`, `err=0`).
