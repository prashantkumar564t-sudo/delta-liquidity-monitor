"""
src/delta_1m_unified_collector.py
100% Python Standard Library 1-minute unified collector for Termux (24/7 or bounded shifts) & Windows.

Features:
- Dual-Domain Ingestion:
  1. Perpetual L2 Orderbooks (depth=20) for BTCUSD, ETHUSD, PAXGUSD, XAUTUSD -> perp_l2_1m
  2. Full Active Options Chain for BTC, ETH, XAUT (All Expiries: 0-DTE, 1-DTE, 2-DTE, WEEKLY, MONTHLY; All Strikes) -> options_chain_1m
  3. System and Battery Telemetry -> collector_health_1m
- Microstructure Metrics (Zero Extra API Calls):
  - spot_1m_change_pct, spread_vs_mark_pct, bid_slippage_pct, ltp_mark_spike_pct, quote_changed, oi, volume_24h
- Drift-corrected 60.0s interval scheduling
- Battery guard with dynamic throttling for low battery on Termux
- Optional automatic Parquet export on clean exit
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from datetime import time as dt_time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
BASE_URL = "https://api.india.delta.exchange"
SETTLEMENT_HOUR_UTC = 12  # 12:00 UTC = 17:30 IST

TARGET_OPTIONS_UNDERLYINGS = ("BTC", "ETH", "XAUT")

PERP_SPECS: dict[str, Decimal] = {
    "BTCUSD": Decimal("0.001"),
    "ETHUSD": Decimal("0.01"),
    "PAXGUSD": Decimal("0.01"),
    "XAUTUSD": Decimal("0.01"),
}

BATTERY_THROTTLE_PCT = 20
THROTTLED_STRIKE_BAND = 5  # When battery < 20% & discharging, limit to ATM +- 5 strikes


class ISTFormatter(logging.Formatter):
    """Format log timestamps in ISO-8601 +05:30 IST."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=IST)
        return dt.isoformat(timespec="seconds")


def setup_logger() -> logging.Logger:
    """Configure structured logger with +05:30 IST timestamps."""
    logger = logging.getLogger("delta_1m_unified_collector")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        formatter = ISTFormatter("%(asctime)s | %(name)s | %(levelname)s | %(message)s")
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger


def get_process_rss_mb() -> float:
    """Read current process RSS in MB via /proc/self/status (POSIX/Termux) or Win32 API."""
    if os.name != "nt":
        try:
            with open("/proc/self/status", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return round(float(line.split()[1]) / 1024.0, 2)
        except Exception:
            return 0.0
    else:
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            handle = ctypes.windll.kernel32.GetCurrentProcess()
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            if ctypes.windll.psapi.GetProcessMemoryInfo(
                handle, ctypes.byref(counters), counters.cb
            ):
                return round(counters.WorkingSetSize / (1024.0 * 1024.0), 2)
        except Exception:
            return 0.0
    return 0.0


def read_health_db(
    health_db_arg: str, logger: logging.Logger
) -> tuple[int | None, str | None, float | None]:
    """
    Query latest battery_pct, status, and mem_avail_mb from Termux health.db (read-only).
    Gracefully falls back to (None, None, None) on Windows or if file is absent.
    """
    candidates = [Path(os.path.expanduser(health_db_arg))]
    if health_db_arg == "~/server/health.db":
        candidates.append(Path(os.path.expanduser("~/server/data/health.db")))

    target_path = next((p for p in candidates if p.exists() and p.is_file()), None)
    if target_path is None:
        return None, None, None

    conn: sqlite3.Connection | None = None
    try:
        uri = f"{target_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        row = conn.execute(
            "SELECT battery_pct, status, mem_avail_mb FROM system_metrics ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            bat_pct = int(row[0]) if row[0] is not None else None
            bat_status = str(row[1]).upper() if row[1] is not None else None
            mem_avail = float(row[2]) if row[2] is not None else None
            return bat_pct, bat_status, mem_avail
    except Exception as exc:
        logger.warning(f"health.db read failed ({target_path}): {exc}\n{traceback.format_exc()}")
    finally:
        if conn is not None:
            conn.close()
    return None, None, None


def is_dns_error(exc: BaseException) -> bool:
    """Return True if exc or its cause/reason is a DNS resolution failure."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        if isinstance(cur, urllib.error.URLError) and isinstance(cur.reason, socket.gaierror):
            return True
        msg = str(cur).lower()
        if (
            "no address associated with hostname" in msg
            or "temporary failure in name resolution" in msg
            or "name or service not known" in msg
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def get_last_tick_minute(conn: sqlite3.Connection) -> int | None:
    """Return the latest recorded UTC minute bucket from collector_health_1m, or None."""
    row = conn.execute("SELECT MAX(timestamp_us) FROM collector_health_1m").fetchone()
    if row and row[0] is not None:
        return int(row[0]) // 60_000_000
    return None


def log_signal_context(
    logger: logging.Logger,
    signum: int,
    tick_idx: int,
    last_tick_minute: int | None,
    start_wall: float,
) -> None:
    """Log signal metadata (PID, PPID, PGID, uptime, RSS) safely outside the C signal handler."""
    now_utc_s = datetime.now(UTC).isoformat(timespec="seconds")
    now_ist_s = datetime.now(IST).isoformat(timespec="seconds")
    pid = os.getpid()
    ppid = os.getppid()
    pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
    uptime_s = round(max(0.0, time.time() - start_wall), 1)
    rss_mb = get_process_rss_mb()
    logger.warning(
        f"Received signal {signum} (SIGTERM) | IST={now_ist_s} | UTC={now_utc_s} | "
        f"pid={pid} | ppid={ppid} | pgid={pgid} | uptime_s={uptime_s} | rss={rss_mb:.2f}MB | "
        f"tick_idx={tick_idx} | last_tick_minute={last_tick_minute} | shutting down cleanly"
    )


def sleep_until_deadline(
    deadline_wall: float,
    should_stop: Callable[[], bool] | None = None,
    chunk_sec: float = 1.0,
) -> None:
    """Sleep in short chunks until wall-clock deadline so Android wakeups snap tightly to :00s."""
    while True:
        if should_stop is not None and should_stop():
            return
        remaining = deadline_wall - time.time()
        if remaining <= 0:
            return
        time.sleep(min(chunk_sec, remaining))


def should_skip_duplicate_minute(
    now_wall: float,
    last_tick_minute: int | None,
    interval_sec: float,
) -> tuple[bool, int]:
    """Return (skip, current_minute) to prevent duplicate ticks in the same UTC minute."""
    current_minute = int(now_wall // 60)
    if interval_sec >= 60.0 and last_tick_minute is not None and current_minute <= last_tick_minute:
        return True, current_minute
    return False, current_minute


def http_get_json(
    endpoint: str,
    timeout: float = 10.0,
    max_retries: int = 4,
    backoff_sec: float = 1.5,
    dns_backoffs: tuple[float, ...] = (2.0, 4.0, 8.0),
    cycle_deadline_mono: float | None = None,
) -> tuple[Any, float]:
    """Fetch JSON from Delta Exchange India REST API with bounded DNS/timeout backoff."""
    url = f"{BASE_URL}{endpoint}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Delta-1M-Unified-Collector/2.0",
            "Accept": "application/json",
        },
        method="GET",
    )
    last_exc: Exception | None = None
    total_attempts = max(max_retries, len(dns_backoffs) + 1)
    for attempt in range(1, total_attempts + 1):
        eff_timeout = timeout
        if cycle_deadline_mono is not None:
            rem = cycle_deadline_mono - time.monotonic()
            if rem <= 1.0:
                break
            eff_timeout = min(timeout, rem)
        t0 = time.perf_counter_ns()
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                rtt_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status} for {endpoint}")
                payload = json.loads(resp.read().decode("utf-8"))
                if not payload.get("success", False):
                    raise RuntimeError(f"Delta API error for {endpoint}: {payload}")
                return payload.get("result"), rtt_ms
        except Exception as exc:
            last_exc = exc
            if is_dns_error(exc):
                if attempt - 1 >= len(dns_backoffs):
                    break
                delay = dns_backoffs[attempt - 1]
            else:
                if attempt >= max_retries:
                    break
                delay = backoff_sec
            if cycle_deadline_mono is not None:
                rem = cycle_deadline_mono - time.monotonic()
                if rem <= 1.0:
                    break
                delay = min(delay, max(0.0, rem - 1.0))
            if delay > 0:
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def parse_expiry_date(symbol: str) -> date | None:
    """Parse DDMMYY suffix from option symbol like C-BTC-99000-261126."""
    parts = symbol.split("-")
    if len(parts) < 4:
        return None
    d_str = parts[-1]
    if len(d_str) != 6 or not d_str.isdigit():
        return None
    try:
        return date(2000 + int(d_str[4:6]), int(d_str[2:4]), int(d_str[0:2]))
    except ValueError:
        return None


def classify_expiry_bucket(exp_d: date, current_utc: datetime) -> str | None:
    """
    Classify option expiry into:
    - 0-DTE: Next settlement (<24h)
    - 1-DTE: +1 Day
    - 2-DTE: +2 Days
    - WEEKLY: 3 to 21 Days
    - MONTHLY: > 21 Days
    Returns None if already settled/expired.
    """
    settle_dt = datetime(exp_d.year, exp_d.month, exp_d.day, SETTLEMENT_HOUR_UTC, 0, tzinfo=UTC)
    if settle_dt <= current_utc:
        return None

    if current_utc.time() < dt_time(SETTLEMENT_HOUR_UTC, 0):
        d0 = current_utc.date()
    else:
        d0 = current_utc.date() + timedelta(days=1)

    delta_days = (exp_d - d0).days
    if delta_days < 0:
        return None
    if delta_days == 0:
        return "0-DTE"
    if delta_days == 1:
        return "1-DTE"
    if delta_days == 2:
        return "2-DTE"
    if 3 <= delta_days <= 21:
        return "WEEKLY"
    return "MONTHLY"


def safe_float(val: Any, default: float | None = None) -> float | None:
    """Convert value to float safely, returning default on empty/invalid inputs."""
    if val in (None, ""):
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def safe_decimal(val: Any) -> Decimal | None:
    """Convert value to Decimal safely, returning None on empty/invalid inputs."""
    if val in (None, ""):
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None


def init_db(db_path: Path) -> sqlite3.Connection:
    """Initialize SQLite WAL database and tables for 1m unified collector."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode = WAL;")
    cur.execute("PRAGMA synchronous = NORMAL;")
    cur.execute("PRAGMA temp_store = MEMORY;")
    cur.execute("PRAGMA cache_size = -4000;")
    cur.execute("PRAGMA busy_timeout = 5000;")

    # 1. Perpetual Futures L2 Orderbook (Depth=20)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS perp_l2_1m (
            timestamp_us INTEGER NOT NULL,
            timestamp_ist TEXT NOT NULL,
            symbol TEXT NOT NULL,
            contract_multiplier TEXT NOT NULL,
            best_bid REAL,
            best_ask REAL,
            mid_price REAL,
            spread REAL,
            spread_bps REAL,
            bid_depth_lots INTEGER NOT NULL,
            ask_depth_lots INTEGER NOT NULL,
            imbalance REAL NOT NULL,
            rtt_ms REAL NOT NULL,
            raw_bids_json TEXT NOT NULL,
            raw_asks_json TEXT NOT NULL,
            PRIMARY KEY (symbol, timestamp_us)
        );
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_perp1m_sym_ts ON perp_l2_1m (symbol, timestamp_us);"
    )

    # 2. Unified 26-Column Options Chain
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS options_chain_1m (
            timestamp_us       INTEGER NOT NULL,
            datetime_ist       TEXT NOT NULL,
            underlying         TEXT NOT NULL,
            symbol             TEXT NOT NULL,
            expiry_bucket      TEXT NOT NULL,
            expiry_date        TEXT NOT NULL,
            option_type        TEXT NOT NULL,
            strike             REAL NOT NULL,
            atm_strike         REAL NOT NULL,
            strike_offset      INTEGER NOT NULL,
            spot_price         REAL NOT NULL,
            spot_1m_change_pct REAL NOT NULL DEFAULT 0.0,
            delta              REAL,
            iv                 REAL,
            mark_price         REAL NOT NULL,
            ltp                REAL,
            best_bid           REAL NOT NULL,
            best_ask           REAL NOT NULL,
            bid_size           REAL NOT NULL,
            ask_size           REAL NOT NULL,
            volume_24h         REAL NOT NULL DEFAULT 0.0,
            oi                 REAL NOT NULL DEFAULT 0.0,
            spread_vs_mark_pct REAL NOT NULL,
            bid_slippage_pct   REAL NOT NULL DEFAULT 0.0,
            ltp_mark_spike_pct REAL NOT NULL DEFAULT 0.0,
            quote_changed      INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (symbol, timestamp_us)
        );
        """
    )
    # Auto-migrate legacy columns if table was created with older schema
    cur.execute("PRAGMA table_info(options_chain_1m);")
    existing_cols = {row[1] for row in cur.fetchall()}
    if "timestamp_ist" in existing_cols and "datetime_ist" not in existing_cols:
        cur.execute("ALTER TABLE options_chain_1m RENAME COLUMN timestamp_ist TO datetime_ist;")
        existing_cols.remove("timestamp_ist")
        existing_cols.add("datetime_ist")

    new_cols_spec = [
        ("spot_1m_change_pct", "REAL NOT NULL DEFAULT 0.0"),
        ("volume_24h", "REAL NOT NULL DEFAULT 0.0"),
        ("oi", "REAL NOT NULL DEFAULT 0.0"),
        ("bid_slippage_pct", "REAL NOT NULL DEFAULT 0.0"),
        ("ltp_mark_spike_pct", "REAL NOT NULL DEFAULT 0.0"),
        ("quote_changed", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for col_name, col_type in new_cols_spec:
        if col_name not in existing_cols:
            cur.execute(f"ALTER TABLE options_chain_1m ADD COLUMN {col_name} {col_type};")

    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_opt1m_under_ts ON options_chain_1m (underlying, timestamp_us);"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_opt1m_exp_bucket ON options_chain_1m (expiry_bucket);"
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_opt1m_ts ON options_chain_1m (timestamp_us);")

    # 3. Collector Device & Network Health
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS collector_health_1m (
            tick_id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp_us INTEGER NOT NULL,
            timestamp_ist TEXT NOT NULL,
            rss_mb REAL NOT NULL,
            battery_pct INTEGER,
            battery_status TEXT,
            mem_avail_mb REAL,
            throttled INTEGER NOT NULL,
            rtt_ms REAL NOT NULL,
            options_count INTEGER NOT NULL,
            perp_count INTEGER NOT NULL,
            errors_count INTEGER NOT NULL
        );
        """
    )
    conn.commit()
    return conn


def build_options_rows(
    tickers: list[dict[str, Any]],
    timestamp_us: int,
    datetime_ist: str,
    now_utc: datetime,
    prev_spots: dict[str, float],
    prev_quotes: dict[str, tuple[float, float]],
    throttled: bool = False,
) -> tuple[list[tuple[Any, ...]], dict[str, float], dict[str, tuple[float, float]]]:
    """
    Extract ALL active expiries and strikes for BTC, ETH, XAUT.
    Computes all 26 unified microstructure columns.
    """
    rows: list[tuple[Any, ...]] = []
    current_spots: dict[str, float] = {}
    new_quotes: dict[str, tuple[float, float]] = {}

    # Pass 1: Extract underlying spot prices
    for t in tickers:
        ctype = t.get("contract_type", "")
        sym = t.get("symbol", "")
        if ctype == "perpetual_futures" or "USD" in sym:
            for u in TARGET_OPTIONS_UNDERLYINGS:
                if sym == f"{u}USD" or t.get("underlying_asset_symbol") == u:
                    sp = safe_float(t.get("spot_price") or t.get("mark_price") or t.get("close"))
                    if sp is not None and sp > 0:
                        current_spots[u] = sp

    # Group valid option tickers by (asset, expiry_date)
    by_asset_expiry: dict[tuple[str, date], list[dict[str, Any]]] = {}

    for t in tickers:
        ctype = t.get("contract_type", "")
        sym = t.get("symbol", "")
        if ctype not in ("call_options", "put_options") and not sym.startswith(("C-", "P-")):
            continue

        matched_u: str | None = None
        for u in TARGET_OPTIONS_UNDERLYINGS:
            if t.get("underlying_asset_symbol") == u or f"-{u}-" in sym:
                matched_u = u
                break
        if not matched_u:
            continue

        exp_d = parse_expiry_date(sym)
        if exp_d is None:
            continue

        settle_dt = datetime(exp_d.year, exp_d.month, exp_d.day, SETTLEMENT_HOUR_UTC, 0, tzinfo=UTC)
        if settle_dt <= now_utc:
            continue

        by_asset_expiry.setdefault((matched_u, exp_d), []).append(t)

    # Pass 2: Calculate ATM strikes, offsets, and row payloads
    for (asset, exp_d), opts in by_asset_expiry.items():
        spot = current_spots.get(asset)
        if spot is None or spot <= 0:
            continue

        bucket = classify_expiry_bucket(exp_d, now_utc)
        if not bucket:
            continue

        # Spot 1-minute velocity
        prev_sp = prev_spots.get(asset)
        spot_1m_change_pct = (
            round(((spot - prev_sp) / prev_sp) * 100.0, 4) if prev_sp and prev_sp > 0 else 0.0
        )

        # Collect unique strikes for this expiry
        unique_strikes = sorted(
            {d for o in opts if (d := safe_decimal(o.get("strike_price"))) is not None}
        )
        if not unique_strikes:
            continue

        spot_dec = Decimal(str(spot))
        atm_dec = min(unique_strikes, key=lambda s: abs(s - spot_dec))
        atm_idx = unique_strikes.index(atm_dec)

        # Map each strike to its integer offset from ATM
        strike_offset_map: dict[Decimal, int] = {
            s: idx - atm_idx for idx, s in enumerate(unique_strikes)
        }

        # If battery throttled, limit to ATM +- THROTTLED_STRIKE_BAND
        if throttled:
            strike_offset_map = {
                s: off for s, off in strike_offset_map.items() if abs(off) <= THROTTLED_STRIKE_BAND
            }

        exp_date_iso = exp_d.isoformat()

        for o in opts:
            k_dec = safe_decimal(o.get("strike_price"))
            if k_dec is None or k_dec not in strike_offset_map:
                continue

            sym = o.get("symbol", "")
            ctype = o.get("contract_type", "")
            opt_type = "CE" if (ctype == "call_options" or sym.startswith("C-")) else "PE"
            quotes = o.get("quotes") or {}
            greeks = o.get("greeks") or {}

            mark_px = safe_float(o.get("mark_price"), default=0.0) or 0.0
            ltp = safe_float(o.get("close") or o.get("last_price"))

            best_bid = safe_float(quotes.get("best_bid"), default=0.0) or 0.0
            best_ask = safe_float(quotes.get("best_ask"), default=0.0) or 0.0
            bid_size = safe_float(quotes.get("bid_size"), default=0.0) or 0.0
            ask_size = safe_float(quotes.get("ask_size"), default=0.0) or 0.0

            volume_24h = safe_float(o.get("volume_24h") or o.get("volume"), default=0.0) or 0.0
            oi = safe_float(o.get("open_interest") or o.get("oi"), default=0.0) or 0.0

            # Microstructure formulas
            if mark_px > 0.0:
                spread_vs_mark_pct = (
                    round(((best_ask - best_bid) / mark_px) * 100.0, 4)
                    if best_bid > 0 and best_ask > 0
                    else 0.0
                )
                bid_slippage_pct = (
                    round(((mark_px - best_bid) / mark_px) * 100.0, 4) if best_bid > 0 else 0.0
                )
                ltp_mark_spike_pct = (
                    round(((ltp - mark_px) / mark_px) * 100.0, 4) if ltp is not None else 0.0
                )
            else:
                spread_vs_mark_pct = 0.0
                bid_slippage_pct = 0.0
                ltp_mark_spike_pct = 0.0

            # Quote churn detection
            prev_q = prev_quotes.get(sym)
            quote_changed = 1 if (prev_q is None or prev_q != (best_bid, best_ask)) else 0
            new_quotes[sym] = (best_bid, best_ask)

            delta = safe_float(greeks.get("delta"))
            iv = safe_float(
                quotes.get("mark_iv")
                or o.get("mark_iv")
                or quotes.get("ask_iv")
                or quotes.get("bid_iv")
            )

            rows.append(
                (
                    timestamp_us,
                    datetime_ist,
                    asset,
                    sym,
                    bucket,
                    exp_date_iso,
                    opt_type,
                    float(k_dec),
                    float(atm_dec),
                    strike_offset_map[k_dec],
                    spot,
                    spot_1m_change_pct,
                    delta,
                    iv,
                    mark_px,
                    ltp,
                    best_bid,
                    best_ask,
                    bid_size,
                    ask_size,
                    volume_24h,
                    oi,
                    spread_vs_mark_pct,
                    bid_slippage_pct,
                    ltp_mark_spike_pct,
                    quote_changed,
                )
            )

    return rows, current_spots, new_quotes


def build_perp_l2_row(
    symbol: str,
    book: dict[str, Any],
    rtt_ms: float,
    timestamp_us: int,
    timestamp_ist: str,
) -> tuple[Any, ...] | None:
    """Parse L2 orderbook snapshot into a perp_l2_1m row."""
    buys = book.get("buy") or []
    sells = book.get("sell") or []
    if not buys or not sells:
        return None

    best_bid = safe_float(buys[0].get("price"))
    best_ask = safe_float(sells[0].get("price"))
    if best_bid is None or best_ask is None:
        return None

    mid = (best_bid + best_ask) / 2.0
    spread = best_ask - best_bid
    spread_bps = (spread / mid) * 10_000.0 if mid > 0 else 0.0
    bid_lots = sum(int(lvl.get("size", 0)) for lvl in buys)
    ask_lots = sum(int(lvl.get("size", 0)) for lvl in sells)
    tot_lots = bid_lots + ask_lots
    imbalance = (bid_lots - ask_lots) / tot_lots if tot_lots > 0 else 0.0

    return (
        timestamp_us,
        timestamp_ist,
        symbol,
        str(PERP_SPECS[symbol]),
        best_bid,
        best_ask,
        mid,
        spread,
        spread_bps,
        bid_lots,
        ask_lots,
        imbalance,
        round(rtt_ms, 2),
        json.dumps(buys, separators=(",", ":")),
        json.dumps(sells, separators=(",", ":")),
    )


def run_collector(
    duration_hours: float,
    interval_sec: float,
    db_path: Path,
    health_db_arg: str,
    max_ticks: int | None,
    export_parquet_dir: Path | None = None,
) -> None:
    """Execute drift-corrected 1-minute unified collection loop."""
    logger = setup_logger()
    conn = init_db(db_path)
    total_duration_sec = duration_hours * 3600.0 if duration_hours > 0 else float("inf")
    start_wall = time.time()
    session_start_us = int(start_wall * 1_000_000)
    tick_idx = 0

    mode_label = (
        f"{duration_hours}h bounded shift" if duration_hours > 0 else "Continuous 24/7 daemon"
    )
    logger.info(
        f"Starting 1m Unified Collector | Mode: {mode_label} | Interval: {interval_sec}s | "
        f"Database: {db_path} | Max Ticks: {max_ticks or 'Unlimited'}"
    )

    prev_spots: dict[str, float] = {}
    prev_quotes: dict[str, tuple[float, float]] = {}
    last_tick_minute: int | None = get_last_tick_minute(conn)
    stop_signal: dict[str, Any] = {"received": False, "signum": None, "logged": False}

    def _handle_sigterm(signum: int, _frame: Any) -> None:
        stop_signal["received"] = True
        stop_signal["signum"] = signum

    prev_sigterm_handler: Any = None
    if threading.current_thread() is threading.main_thread():
        prev_sigterm_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        while not stop_signal["received"]:
            if max_ticks is not None and tick_idx >= max_ticks:
                break
            if duration_hours > 0 and (time.time() - start_wall) >= total_duration_sec:
                break

            now_wall = time.time()
            tick_mono_start = time.monotonic()
            skip_dup, current_minute = should_skip_duplicate_minute(
                now_wall=now_wall,
                last_tick_minute=last_tick_minute,
                interval_sec=interval_sec,
            )
            if skip_dup:
                next_minute_wall = (current_minute + 1) * 60.0
                sleep_until_deadline(
                    next_minute_wall,
                    should_stop=lambda: bool(stop_signal["received"]),
                )
                continue

            now_utc = datetime.fromtimestamp(now_wall, tz=UTC)
            now_ist = now_utc.astimezone(IST)
            ts_us = int(now_wall * 1_000_000)
            ts_ist = now_ist.strftime("%Y-%m-%d %H:%M:%S")

            bat_pct, bat_status, mem_avail = read_health_db(health_db_arg, logger)
            throttled = (
                bat_pct is not None
                and bat_pct < BATTERY_THROTTLE_PCT
                and bat_status == "DISCHARGING"
            )

            errors_count = 0
            dns_unreachable = False
            rtts: list[float] = []
            opt_rows: list[tuple[Any, ...]] = []
            perp_rows: list[tuple[Any, ...]] = []

            cycle_deadline = (tick_mono_start + 45.0) if interval_sec >= 60.0 else None

            # 1. Capture Full Options Surface
            try:
                tickers, t_rtt = http_get_json(
                    "/v2/tickers",
                    timeout=12.0,
                    cycle_deadline_mono=cycle_deadline,
                )
                rtts.append(t_rtt)
                if isinstance(tickers, list):
                    opt_rows, new_spots, new_quotes = build_options_rows(
                        tickers=tickers,
                        timestamp_us=ts_us,
                        datetime_ist=ts_ist,
                        now_utc=now_utc,
                        prev_spots=prev_spots,
                        prev_quotes=prev_quotes,
                        throttled=throttled,
                    )
                    prev_spots.update(new_spots)
                    prev_quotes = new_quotes
            except Exception as exc:
                errors_count += 1
                if is_dns_error(exc):
                    dns_unreachable = True
                    logger.error(
                        f"Tick {tick_idx + 1} /v2/tickers DNS unreachable (fast-abort cycle): {exc}"
                    )
                else:
                    logger.error(
                        f"Tick {tick_idx + 1} /v2/tickers failed: {exc}\n{traceback.format_exc()}"
                    )

            # 2. Capture Perpetual L2 Depth=20 Books (bounded by per-tick budget for 1m continuity)
            for sym in PERP_SPECS:
                if dns_unreachable:
                    errors_count += 1
                    continue
                if interval_sec >= 60.0 and (time.monotonic() - tick_mono_start) > 45.0:
                    errors_count += 1
                    logger.warning(
                        f"Tick {tick_idx + 1} L2 {sym} skipped: tick network budget (>45s) exceeded"
                    )
                    continue
                try:
                    book, b_rtt = http_get_json(
                        f"/v2/l2orderbook/{sym}?depth=20",
                        timeout=8.0,
                        max_retries=2,
                        backoff_sec=0.75,
                        dns_backoffs=(2.0,),
                        cycle_deadline_mono=cycle_deadline,
                    )
                    rtts.append(b_rtt)
                    if isinstance(book, dict):
                        row = build_perp_l2_row(sym, book, b_rtt, ts_us, ts_ist)
                        if row is not None:
                            perp_rows.append(row)
                except Exception as exc:
                    errors_count += 1
                    if is_dns_error(exc):
                        dns_unreachable = True
                        logger.error(
                            f"Tick {tick_idx + 1} L2 {sym} DNS unreachable (fast-abort cycle): {exc}"
                        )
                    else:
                        logger.error(
                            f"Tick {tick_idx + 1} L2 {sym} failed: {exc}\n{traceback.format_exc()}"
                        )

            rss_mb = get_process_rss_mb()
            avg_rtt = round(sum(rtts) / len(rtts), 2) if rtts else 0.0

            # 3. Batch SQLite Commit
            cur = conn.cursor()
            if perp_rows:
                cur.executemany(
                    """
                    INSERT OR IGNORE INTO perp_l2_1m (
                        timestamp_us, timestamp_ist, symbol, contract_multiplier,
                        best_bid, best_ask, mid_price, spread, spread_bps,
                        bid_depth_lots, ask_depth_lots, imbalance, rtt_ms,
                        raw_bids_json, raw_asks_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    perp_rows,
                )
            if opt_rows:
                cur.executemany(
                    """
                    INSERT OR IGNORE INTO options_chain_1m (
                        timestamp_us, datetime_ist, underlying, symbol,
                        expiry_bucket, expiry_date, option_type, strike,
                        atm_strike, strike_offset, spot_price, spot_1m_change_pct,
                        delta, iv, mark_price, ltp, best_bid, best_ask,
                        bid_size, ask_size, volume_24h, oi,
                        spread_vs_mark_pct, bid_slippage_pct, ltp_mark_spike_pct,
                        quote_changed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    opt_rows,
                )
            cur.execute(
                """
                INSERT INTO collector_health_1m (
                    timestamp_us, timestamp_ist, rss_mb, battery_pct,
                    battery_status, mem_avail_mb, throttled, rtt_ms,
                    options_count, perp_count, errors_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ts_us,
                    ts_ist,
                    rss_mb,
                    bat_pct,
                    bat_status,
                    mem_avail,
                    1 if throttled else 0,
                    avg_rtt,
                    len(opt_rows),
                    len(perp_rows),
                    errors_count,
                ),
            )
            conn.commit()
            last_tick_minute = current_minute

            tick_idx += 1
            logger.info(
                f"Tick {tick_idx:03d} | perp={len(perp_rows)} | opts={len(opt_rows):4d} | "
                f"rss={rss_mb:.2f}MB | bat={bat_pct}% ({bat_status}) | "
                f"throttled={throttled} | rtt={avg_rtt:.1f}ms | err={errors_count}"
            )

            if stop_signal["received"]:
                log_signal_context(
                    logger=logger,
                    signum=int(stop_signal["signum"] or signal.SIGTERM),
                    tick_idx=tick_idx,
                    last_tick_minute=last_tick_minute,
                    start_wall=start_wall,
                )
                stop_signal["logged"] = True
                break
            if max_ticks is not None and tick_idx >= max_ticks:
                break
            if duration_hours > 0 and (time.time() - start_wall) >= total_duration_sec:
                break

            # Wall-clock minute-aligned chunked deadline sleep (resilient to Android Doze suspend)
            if interval_sec > 0:
                now_wall = time.time()
                next_tick_wall = ((now_wall // interval_sec) + 1) * interval_sec
                sleep_until_deadline(
                    next_tick_wall,
                    should_stop=lambda: bool(stop_signal["received"]),
                )

    except KeyboardInterrupt:
        logger.info("Collector interrupted by user.")
    finally:
        if stop_signal["received"] and not stop_signal["logged"]:
            log_signal_context(
                logger=logger,
                signum=int(stop_signal["signum"] or signal.SIGTERM),
                tick_idx=tick_idx,
                last_tick_minute=last_tick_minute,
                start_wall=start_wall,
            )
            stop_signal["logged"] = True
        if prev_sigterm_handler is not None:
            signal.signal(signal.SIGTERM, prev_sigterm_handler)
        conn.close()
        logger.info(f"Collector stopped cleanly after {tick_idx} ticks.")

        # Automatic Parquet export on clean exit if requested
        if export_parquet_dir is not None:
            try:
                from scripts.export_1m_parquet import export_sqlite_to_parquet

                logger.info(f"Exporting session to Parquet: {export_parquet_dir}")
                export_sqlite_to_parquet(
                    db_path=db_path,
                    output_dir=export_parquet_dir,
                    from_ts_us=session_start_us,
                )
            except Exception as e:
                logger.error(f"Parquet auto-export warning: {e}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Delta Exchange Unified 1-Minute Full Microstructure Collector"
    )
    parser.add_argument(
        "--duration-hours",
        type=float,
        default=0.0,
        help="Run duration in hours (default: 0.0 for continuous 24/7 daemon mode)",
    )
    parser.add_argument(
        "--interval-sec",
        type=float,
        default=60.0,
        help="Tick interval in seconds (default: 60.0)",
    )
    parser.add_argument(
        "--db-path",
        default="data/telemetry_1m.db",
        help="SQLite WAL output path (default: data/telemetry_1m.db)",
    )
    parser.add_argument(
        "--health-db",
        default="~/server/health.db",
        help="Termux health.db path (default: ~/server/health.db)",
    )
    parser.add_argument(
        "--export-parquet-dir",
        default=None,
        help="Optional directory to auto-export ZSTD Parquet upon exit",
    )
    parser.add_argument(
        "--max-ticks",
        type=int,
        default=None,
        help="Optional max ticks for testing/smoke runs",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    export_dir = Path(args.export_parquet_dir) if args.export_parquet_dir else None
    run_collector(
        duration_hours=args.duration_hours,
        interval_sec=args.interval_sec,
        db_path=Path(args.db_path),
        health_db_arg=args.health_db,
        max_ticks=args.max_ticks,
        export_parquet_dir=export_dir,
    )
