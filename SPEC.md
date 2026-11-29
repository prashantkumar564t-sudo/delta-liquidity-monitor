# Delta 1-Minute Unified Microstructure Collector — System Specification (SPEC)

## 1. Executive Overview
The Delta 1-Minute Unified Microstructure Collector (`src/delta_1m_unified_collector.py`) is a zero-dependency, Python standard library high-frequency data engine designed to operate continuously (24/7) on mobile Termux and in bounded shifts on GitHub Actions / Windows.

It replaces the legacy high-frequency 5-second collector (`options_microstructure.db`, which grew to 13.05 GB across 44.2M rows) with a drift-corrected, space-optimized 60.0-second cadence that preserves 100% of the active option chain surface and perpetual orderbooks while achieving a **98.5% storage reduction** when compressed to Apache Parquet via DuckDB ZSTD-19.

---

## 2. Ingestion Domains & Cadence
* **Execution Interval:** Fixed `60.0s` drift-corrected loop (`next_tick = start_mono + (tick_idx * interval_sec)`).
* **Target Options Underlyings:** Strictly **3 assets**: `BTC`, `ETH`, and `XAUT` (Tether Gold). `PAXG` is excluded from options.
* **Options Strike & Tenor Breadth:**
  - **All Active Expiries:** `0-DTE` (<24h), `1-DTE` (+1d), `2-DTE` (+2d), `WEEKLY` (3-21d), and `MONTHLY` (>21d).
  - **Full Strike Range:** Captures all listed Call (`CE`) and Put (`PE`) strikes across the entire moneyness surface (~1,000–1,010 contracts per snapshot).
  - **Relative Indexing:** Computes instantaneous `atm_strike` and integer `strike_offset` (e.g. -15 to +15 from ATM) for every strike.
* **Perpetual L2 Orderbook Depth:** Depth=20 bid/ask levels with imbalance and raw JSON snapshots for:
  - `BTCUSD` (contract multiplier: `0.001`)
  - `ETHUSD` (contract multiplier: `0.01`)
  - `PAXGUSD` (contract multiplier: `0.01`)
  - `XAUTUSD` (contract multiplier: `0.01`)
* **Hardware & Battery Telemetry:** Reads Termux battery percentage, charging status, and available RAM (`collector_health_1m`). Dynamically throttles to ATM ± 5 strikes if battery falls below 20% while discharging.

---

## 3. Database Schema Definitions (SQLite WAL)

### A. `options_chain_1m` (26 Unified Columns)
```sql
CREATE TABLE IF NOT EXISTS options_chain_1m (
    timestamp_us       INTEGER NOT NULL,       -- Epoch in microseconds (UTC)
    datetime_ist       TEXT NOT NULL,          -- Formatted IST (YYYY-MM-DD HH:MM:SS)
    underlying         TEXT NOT NULL,          -- 'BTC', 'ETH', 'XAUT'
    symbol             TEXT NOT NULL,          -- e.g. 'C-BTC-95000-291126'
    expiry_bucket      TEXT NOT NULL,          -- '0-DTE', '1-DTE', '2-DTE', 'WEEKLY', 'MONTHLY'
    expiry_date        TEXT NOT NULL,          -- 'YYYY-MM-DD'
    option_type        TEXT NOT NULL,          -- 'CE' or 'PE'
    strike             REAL NOT NULL,          -- Strike price USD
    atm_strike         REAL NOT NULL,          -- Nearest ATM strike USD
    strike_offset      INTEGER NOT NULL,       -- Integer distance from ATM strike
    spot_price         REAL NOT NULL,          -- Underlying index price USD
    spot_1m_change_pct REAL NOT NULL,          -- 1-minute spot velocity return (%)
    delta              REAL,                   -- Black-Scholes Delta (-1.0 to 1.0)
    iv                 REAL,                   -- Annualized Implied Volatility
    mark_price         REAL NOT NULL,          -- Official Delta settlement mark price
    ltp                REAL,                   -- Last Traded Price (nullable if unexecuted)
    best_bid           REAL NOT NULL,          -- Top of the book L1 Bid
    best_ask           REAL NOT NULL,          -- Top of the book L1 Ask
    bid_size           REAL NOT NULL,          -- Contracts available at best bid
    ask_size           REAL NOT NULL,          -- Contracts available at best ask
    volume_24h         REAL NOT NULL,          -- 24h traded turnover
    oi                 REAL NOT NULL,          -- Total Open Interest
    spread_vs_mark_pct REAL NOT NULL,          -- ((best_ask - best_bid) / mark_price) * 100
    bid_slippage_pct   REAL NOT NULL,          -- ((mark_price - best_bid) / mark_price) * 100
    ltp_mark_spike_pct REAL NOT NULL,          -- ((ltp - mark_price) / mark_price) * 100
    quote_changed      INTEGER NOT NULL,       -- 1 if bid/ask shifted from previous tick, else 0
    PRIMARY KEY (symbol, timestamp_us)
);
CREATE INDEX IF NOT EXISTS idx_opt1m_under_ts ON options_chain_1m (underlying, timestamp_us);
CREATE INDEX IF NOT EXISTS idx_opt1m_exp_bucket ON options_chain_1m (expiry_bucket);
CREATE INDEX IF NOT EXISTS idx_opt1m_ts ON options_chain_1m (timestamp_us);
```

### B. `perp_l2_1m` (15 Columns)
```sql
CREATE TABLE IF NOT EXISTS perp_l2_1m (
    timestamp_us        INTEGER NOT NULL,
    timestamp_ist       TEXT NOT NULL,
    symbol              TEXT NOT NULL,          -- 'BTCUSD', 'ETHUSD', 'PAXGUSD', 'XAUTUSD'
    contract_multiplier TEXT NOT NULL,
    best_bid            REAL,
    best_ask            REAL,
    mid_price           REAL,
    spread              REAL,
    spread_bps          REAL,
    bid_depth_lots      INTEGER NOT NULL,       -- Sum of contracts across top 20 bids
    ask_depth_lots      INTEGER NOT NULL,       -- Sum of contracts across top 20 asks
    imbalance           REAL NOT NULL,          -- (bid_lots - ask_lots) / (bid_lots + ask_lots)
    rtt_ms              REAL NOT NULL,          -- API round-trip latency
    raw_bids_json       TEXT NOT NULL,          -- JSON string of [[px, sz], ...]
    raw_asks_json       TEXT NOT NULL,          -- JSON string of [[px, sz], ...]
    PRIMARY KEY (symbol, timestamp_us)
);
CREATE INDEX IF NOT EXISTS idx_perp1m_sym_ts ON perp_l2_1m (symbol, timestamp_us);
```

### C. `collector_health_1m` (12 Columns)
```sql
CREATE TABLE IF NOT EXISTS collector_health_1m (
    tick_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_us   INTEGER NOT NULL,
    timestamp_ist  TEXT NOT NULL,
    rss_mb         REAL NOT NULL,              -- Process VmRSS in MB
    battery_pct    INTEGER,                   -- Termux battery level (0-100)
    battery_status TEXT,                      -- 'CHARGING', 'DISCHARGING', etc.
    mem_avail_mb   REAL,                      -- Available system RAM
    throttled      INTEGER NOT NULL,          -- 1 if low battery throttling active, else 0
    rtt_ms         REAL NOT NULL,             -- Average HTTP network RTT
    options_count  INTEGER NOT NULL,          -- Total option rows written this tick
    perp_count     INTEGER NOT NULL,          -- Total perp rows written this tick
    errors_count   INTEGER NOT NULL           -- Network or parsing errors this tick
);
```

---

## 4. Space-Optimized Parquet Export Architecture
* **Tool:** `scripts/export_1m_parquet.py` powered by DuckDB 2.0 with max ZSTD compression (`COMPRESSION ZSTD, COMPRESSION_LEVEL 19`).
* **Physical Row Ordering:** Data is explicitly ordered (`ORDER BY underlying, expiry_date, strike, timestamp_us` for options; `ORDER BY symbol, timestamp_us` for perps) prior to export. This allows ZSTD bit-packing to achieve maximum entropy compression.
* **Calibrated Compression Ratio:**
  - Raw uncompressed SQLite row payload: ~`260 bytes / row`
  - DuckDB ZSTD-19 Parquet payload: **`51.4 bytes / row`**
  - **Full Day 24/7 Options + Perp Ingestion:** $\approx \mathbf{72 \text{ MB to } 75 \text{ MB per day!}}$ (down from ~1.1 GB uncompressed SQLite/day).

---

## 5. Dual Execution Plane Architecture

### A. Mobile Termux (Primary 24/7 Engine)
* **Cadence:** Perpetual 60.0s drift-corrected continuous daemon (`delta_1m_247` in tmux).
* **Storage Destination:** Local SQLite WAL (`data/telemetry_1m.db`) synced incrementally to `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/` every 6 hours via Windows Scheduled Task (`Delta_Termux_1m_Parquet_Sync`).

### B. GitHub Actions Cloud Shifts (Google Apps Script Driven)
* **Trigger Mechanism:** Pure `workflow_dispatch` (hardcoded GitHub `schedule: cron` completely removed to eliminate delays or untracked runner overruns).
* **Dispatcher:** Google Apps Script (`POST /repos/prashantkumar564t-sudo/delta-liquidity-monitor/actions/workflows/delta_1m_4shift_collector.yml/dispatches`) passing `shift_name` and `duration_minutes`.
* **Storage Destination:** `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified_GHA/` (isolated from Termux to prevent filename collisions).
* **Extended Shift Coverage:** 5 hours (300 minutes) per shift × 4 shifts/day = **20 hours/day** of high-reliability cloud collection.
* **Handover & Timeout Controls:** Hard `timeout-minutes: 350`, giving 300 minutes for 1m unified collection plus a 50-minute graceful window for DuckDB ZSTD-19 Parquet export, `rclone` Drive sync, and Telegram alerts before GitHub's 360-minute hard cutoff.
### C. Automated Zero-Disk Google Drive Quality Auditor (`DeltaChainMonitor_15m`)
* **Cadence:** Every 15 minutes (`PT15M`) via silent Windows Scheduled Task executing `scripts/watch_drive_15m.py` with `pythonw.exe`.
* **Scope:** Dual-folder scanning across both `Delta_Options/1m_Unified_GHA/` and `Delta_Options/1m_Unified/`.
* **Zero-Disk Engine:** Downloads newly detected Parquet files to `%TEMP%\delta_chain_monitor_tmp\`, executes in-memory DuckDB quality audit (total rows, distinct minutes, underlying breakdown, 0 duplicates, critical null checks), logs to `logs/drive_monitor.log` & `.jsonl`, updates `data/drive_monitor_state.json` on `PASS`, and immediately unlinks the local temporary file (`0 bytes` disk footprint). Drive files remain untouched.

---

## 6. Historical 1-Minute Backfill Architecture (Nov 17 – Nov 29, 2026)
* **Source Dataset:** Legacy 5-second tick snapshots from `options_microstructure.db` (44,220,124 raw rows, 14.01 GB).
* **Downsampling Method:** In-memory DuckDB partition filter (`QUALIFY ROW_NUMBER() OVER (PARTITION BY symbol, (timestamp_us // 60000000) ORDER BY timestamp_us DESC) = 1`) retaining the latest orderbook snapshot within each 60-second window.
* **Storage Optimization:** Exported with ZSTD level 19 compression (`ORDER BY underlying, expiry_date, strike, timestamp_us`) yielding **4,636,136 total rows** at **51.4 bytes/row** (227.30 MB consolidated).
* **Storage Location on Google Drive:** `gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/`
  - 13 daily partitioned files: `delta_1m_options_backfill_YYYYMMDD_IST.parquet`
  - 1 consolidated master backfill: `delta_1m_options_backfill_20261117_20261129_IST.parquet`
* **Integrity Gates:** Zero duplicate keys, valid Parquet footers, and full chronological continuity (`2026-11-17 15:49:31` -> `2026-11-29 17:16:38 IST`).
