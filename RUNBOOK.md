# Delta 1-Minute Unified Collector — Operational Runbook (RUNBOOK)

## 1. Termux 24/7 Mobile Operations (`10.234.123.210:8022`)

### Daemon Management via `tmux`
The 24/7 collector runs in a persistent tmux session named `delta_1m_247`:

```bash
# 1. Connect to Termux over SSH
ssh termux

# 2. Check active tmux sessions
tmux ls

# 3. View live collector stdout/stderr
tail -f ~/server/logs/delta_1m.log

# 4. Attach to live session (Ctrl+B then D to detach without stopping)
tmux attach -t delta_1m_247

# 5. Stop the collector gracefully
tmux kill-session -t delta_1m_247
pkill -f 'apps/delta_1m_unified_collector.py'

# 6. Start / Restart continuous 24/7 collector
cd ~/server
tmux new-session -d -s delta_1m_247 'python3 -u apps/delta_1m_unified_collector.py \
  --db-path data/telemetry_1m.db \
  --health-db data/health.db \
  --interval-sec 60.0 \
  --duration-hours 0.0 >> logs/delta_1m.log 2>&1'
```

### Telemetry & Database Health Check
```bash
# Inspect total options rows and latest timestamp
sqlite3 ~/server/data/telemetry_1m.db "SELECT count(*), max(datetime_ist) FROM options_chain_1m;"

# Check available disk storage (keep > 10 GB free)
df -h /data

# Check running processes and memory footprint
ps aux | grep delta_1m
```

### Watchdog, Wake-Lock & SIGTERM Diagnostics
* **Unconditional Wake-Lock (`~/server/start_server.sh`):** The 2-minute cron job (`~/server/start_server.sh`) runs `termux-wake-lock` unconditionally on every invocation (not only on recovery) to prevent Android Doze from stretching `time.sleep()` past `:00s`.
* **Watchdog Race Guard (`~/server/start_server.sh` & `~/server/scripts/watchdog_delta.sh`):** `start_server.sh` checks both `watchdog_delta.sh` and `delta_1m_unified_collector.py` before killing/recreating `delta_1m_247`, avoiding collisions during `watchdog_delta.sh`'s 5-second restart window.
* **SIGTERM Logging & DNS Fast-Abort:** On `SIGTERM`, `delta_1m_unified_collector.py` logs exact `IST`/`UTC` timestamps, `tick_idx`, and `last_tick_minute` to `~/server/logs/delta_1m.log` before exiting cleanly. On `socket.gaierror` (`Errno 7`), retries abort immediately (`< 1s`) for that cycle so `:00s` cadence resumes on the next minute.
* **Inspect Watchdog & Signal Logs:**
  ```bash
  tail -n 30 ~/server/logs/watchdog.log
  grep -n "SIGTERM\|DNS unreachable" ~/server/logs/delta_1m.log | tail -n 20
  ```

---

## 2. Laptop-Driven Incremental Sync to Google Drive

To incrementally back up data from Termux directly to Google Drive without downloading the full multi-gigabyte database:

```powershell
# Navigate to repository root
cd "D:\00_WORKSPACE\01_PROJECTS\crypto_quant\delta-liquidity-monitor"

# 1. Check sync status without executing (dry run)
python scripts/sync_termux_to_drive.py --dry-run

# 2. Execute incremental sync (extracts delta, converts to ZSTD-19 Parquet, uploads to Drive, updates watermark)
python scripts/sync_termux_to_drive.py
```

### Google Drive Storage Destination:
* **Target Drive Folder:** `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/`
* **File Naming Pattern:**
  - `delta_1m_options_YYYYMMDD_HHMM_IST.parquet`
  - `delta_1m_perps_YYYYMMDD_HHMM_IST.parquet`
* **Verification Command:**
  ```powershell
  rclone check ./exports gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/ --include "*.parquet" --one-way --size-only
  ```
* **Drive Quota Status (`rclone about gdrive:`):**
  - Total: `5.000 TiB`
  - Used: `~5.940 GiB`
  - Free: `4.994 TiB` (99.88% Free)

---

## 3. Automated Windows Sync (Hotspot-Safe)

A dedicated Windows Scheduled Task `Delta_Termux_1m_Parquet_Sync` runs every 6 hours with automatic catch-up (`StartWhenAvailable`).

### Wrapper Script: `scripts/run_termux_sync.ps1`
* Performs a non-blocking 3-second TCP handshake to Termux (`10.234.123.210:8022`).
* If unreachable (offline or away from phone hotspot), exits cleanly with code `0`.
* If reachable, executes `uv run python scripts/sync_termux_to_drive.py` and logs output to `logs/windows_sync.log`.

### Task Management Commands:
```powershell
# Check scheduled task status
Get-ScheduledTask -TaskName "Delta_Termux_1m_Parquet_Sync"

# Manually trigger immediate sync
Start-ScheduledTask -TaskName "Delta_Termux_1m_Parquet_Sync"

# View recent execution history & logs
Get-ScheduledTaskInfo -TaskName "Delta_Termux_1m_Parquet_Sync"
Get-Content "logs/windows_sync.log" -Tail 20
```

---

## 4. Manual Local Export (SQLite to Parquet)

To export a local SQLite database or slice to max-ZSTD Parquet:

```powershell
python scripts/export_1m_parquet.py \
  --db-path "data/telemetry_1m.db" \
  --output-dir "exports" \
  --compression-level 19
```

---

## 5. Google Apps Script Cloud Dispatcher (`workflow_dispatch`)

GitHub Actions `delta_1m_4shift_collector.yml` has no internal `schedule: cron` triggers; it is triggered exclusively on-demand via `workflow_dispatch` by Google Apps Script using the GitHub REST API:

* **Apps Script Project ID:** `12zGbcCEdWi-wyxKpxNH9bCfC661s_7HRkLepKUU25V_VKXIeMcwHzu_M`
* **Apps Script Web URL:** [Google Apps Script Editor](https://script.google.com/d/12zGbcCEdWi-wyxKpxNH9bCfC661s_7HRkLepKUU25V_VKXIeMcwHzu_M/edit)
* **Local Folder:** `gas_trigger/` (`Code.gs`, `appsscript.json`, `.clasp.json`)
* **Endpoint:** `POST https://api.github.com/repos/prashantkumar564t-sudo/delta-liquidity-monitor/actions/workflows/delta_1m_4shift_collector.yml/dispatches`
* **Payload Parameters:**
  - `ref`: `"main"`
  - `inputs.duration_minutes`: `"300"` (5 hours per shift; or `"2"` for smoke testing)
  - `inputs.shift_name`: `"05:30_IST"`, `"11:30_IST"`, `"17:00_IST"`, `"23:30_IST"`, or `"smoke_test"`
* **Job Timeout:** `timeout-minutes: 350` (300 min collection + 50 min buffer for DuckDB ZSTD-19 Parquet export, `rclone` upload, and Telegram notification, well within GitHub's 360-min limit).
* **Coverage & Quota:** 4 shifts × 5 hours = **20 hours/day** cloud coverage on a PUBLIC repository with unlimited Actions runner minutes.
* **Output Isolation:** Uploads ZSTD-19 Parquet files to `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified_GHA/` (separate from Termux sync).

### Daily IST Shifts & Handlers:
| Shift Label | Time (IST) | Handler Function | Strategic Liquidity Window |
|---|---|---|---|
| `05:30_IST` | 05:30 AM | `triggerShift0530Ist()` | Asia Early / Pre-Market Liquidity |
| `11:30_IST` | 11:30 AM | `triggerShift1130Ist()` | Asian Midday / European Pre-Open |
| `17:00_IST` | 05:00 PM | `triggerShift1700Ist()` | Delta Daily Settlement Window (17:00-17:30 IST) |
| `23:30_IST` | 11:30 PM | `triggerShift2330Ist()` | US Regular Session / High-Beta Evening |

### One-Time Setup & Deployment:
1. **Deploy Code via clasp:**
   ```powershell
   cd gas_trigger
   clasp push -f
   ```
2. **Setup Daily Triggers:**
   In the Apps Script Editor, select `setupFourShiftTriggers` from the function dropdown and click **Run**. This idempotently purges any legacy triggers and registers the 4 exact daily time-driven triggers in `Asia/Kolkata` time.
3. **Verify Smoke Dispatch:**
   Select `testSmokeDispatch` from the function dropdown and click **Run** (dispatches 2-minute smoke test).

---

## 6. Local 15-Minute Google Drive Watcher & Automated Audit (`DeltaChainMonitor_15m`)

To independently monitor and verify Parquet files uploaded to Google Drive from both Termux (`1m_Unified/`) and GitHub Actions (`1m_Unified_GHA/`) with a **0-disk footprint**, a silent background watcher runs on Windows:

### 6.1 Scripts & Log Locations:
* **Watcher Entrypoint:** [`scripts/watch_drive_15m.py`](file:///D:/00_WORKSPACE/01_PROJECTS/crypto_quant/delta-liquidity-monitor/scripts/watch_drive_15m.py)
* **Audit Engine:** [`scripts/check_drive_shifts.py`](file:///D:/00_WORKSPACE/01_PROJECTS/crypto_quant/delta-liquidity-monitor/scripts/check_drive_shifts.py)
* **State Tracker:** `data/drive_monitor_state.json` (gitignored)
* **Audit Logs:** `logs/drive_monitor.log` (human-readable) & `logs/drive_monitor.jsonl` (structured machine log)
* **Watcher Log:** `logs/drive_watcher.log`
* **Lock File:** `logs/watch_drive.lock` (stale-safe after 15 min)

### 6.2 Manual CLI Commands:
```powershell
# Fast check (< 4s clean exit 0 if no new files)
uv run python scripts/watch_drive_15m.py

# Force full re-audit of all Google Drive files
uv run python scripts/check_drive_shifts.py --force

# Dry-run audit check (list pending files without downloading)
uv run python scripts/check_drive_shifts.py --dry-run
```

### 6.3 Windows Scheduled Task (`DeltaChainMonitor_15m`):
Runs silently every 15 minutes via `pythonw.exe` without console windows:
```powershell
# Inspect task status, last result, and next run time
Get-ScheduledTask -TaskName "DeltaChainMonitor_15m" | Get-ScheduledTaskInfo

# Trigger immediate manual run
Start-ScheduledTask -TaskName "DeltaChainMonitor_15m"

# View recent watcher log entries
Get-Content "logs/drive_watcher.log" -Tail 20

# View latest DuckDB data quality audit reports
Get-Content "logs/drive_monitor.log" -Tail 40
```

---

## 7. Protected Services (Must Never Be Interrupted)
When maintaining Termux, ensure these essential services remain running:
* **`sshd` (Port 8022):** Remote terminal access.
* **`crond` (PID ~697):** Cron runner for market tasks.
* **`health_mon` (`monitor.py`):** 5-second hardware telemetry daemon in tmux.
* **`atx_agent` & `pihux_peer`:** Android automation and PihuX desktop bridges.
