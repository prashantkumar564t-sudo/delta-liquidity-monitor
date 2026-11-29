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

---

## 3. Manual Local Export (SQLite to Parquet)

To export a local SQLite database or slice to max-ZSTD Parquet:

```powershell
python scripts/export_1m_parquet.py \
  --db-path "data/telemetry_1m.db" \
  --output-dir "exports" \
  --compression-level 19
```

---

## 4. Protected Services (Must Never Be Interrupted)
When maintaining Termux, ensure these essential services remain running:
* **`sshd` (Port 8022):** Remote terminal access.
* **`crond` (PID ~697):** Cron runner for market tasks.
* **`health_mon` (`monitor.py`):** 5-second hardware telemetry daemon in tmux.
* **`atx_agent` & `pihux_peer`:** Android automation and PihuX desktop bridges.
