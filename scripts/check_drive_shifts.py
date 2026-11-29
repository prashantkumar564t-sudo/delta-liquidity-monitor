#!/usr/bin/env python3
"""Monitor, audit, and log new Parquet files across Google Drive 1m Unified folders.

Performs zero-disk data quality audits on Google Drive Parquet files:
- Inspects both GHA shifts (1m_Unified_GHA) and Termux 24/7 syncs (1m_Unified).
- Identifies unanalyzed files via state tracking in data/drive_monitor_state.json.
- Downloads files one at a time to a temporary directory (%TEMP%/delta_chain_monitor_tmp).
- Executes in-memory DuckDB data quality audits (row counts, minutes, symbols, nulls, duplicates).
- Logs audit results to logs/drive_monitor.log and logs/drive_monitor.jsonl.
- Updates state ONLY when status is PASS.
- Immediately removes local temporary files (0 disk footprint, Drive files untouched).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
STATE_FILE = DATA_DIR / "drive_monitor_state.json"
LOG_FILE = LOGS_DIR / "drive_monitor.log"
JSONL_FILE = LOGS_DIR / "drive_monitor.jsonl"

DEFAULT_REMOTES = [
    ("GHA", "gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified_GHA/"),
    ("Termux", "gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/"),
]

DEFAULT_TEMP_DIR = Path(tempfile.gettempdir()) / "delta_chain_monitor_tmp"
SUBPROCESS_FLAGS = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW

OPTIONS_STRICT_COLUMNS: tuple[str, ...] = (
    "timestamp_us",
    "symbol",
    "underlying",
    "option_type",
    "strike",
    "expiry_date",
    "mark_price",
)

OPTIONS_METRIC_COLUMNS: tuple[str, ...] = (
    "delta",
    "iv",
    "oi",
)

PERP_STRICT_COLUMNS: tuple[str, ...] = (
    "timestamp_us",
    "symbol",
    "best_bid",
    "best_ask",
    "mark_price",
)

logger = logging.getLogger("check_drive_shifts")


def configure_logging(verbose: bool = False) -> None:
    """Set up console and file logging."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(console_handler)
    root.addHandler(file_handler)


def load_state() -> dict[str, Any]:
    """Load monitor state tracking previously analyzed files."""
    if not STATE_FILE.is_file():
        return {"version": 2, "last_run_ist": None, "processed_files": {}}
    try:
        with STATE_FILE.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
            if not isinstance(data, dict):
                return {"version": 2, "last_run_ist": None, "processed_files": {}}
            data.setdefault("processed_files", {})
            return data
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Failed to parse %s: %s; starting fresh.", STATE_FILE, exc)
        return {"version": 2, "last_run_ist": None, "processed_files": {}}


def save_state(state: dict[str, Any]) -> None:
    """Atomically persist state JSON."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_FILE.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False)
    tmp_path.replace(STATE_FILE)


def list_remote_parquet_files(
    remote_path: str,
    timeout_sec: int = 35,
) -> list[dict[str, Any]]:
    """List .parquet files in Google Drive using rclone lsjson."""
    cmd = [
        "rclone",
        "lsjson",
        remote_path,
        "--include",
        "*.parquet",
        "--files-only",
    ]
    logger.debug("Executing: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"rclone lsjson timed out after {timeout_sec}s for {remote_path}"
        ) from exc
    except FileNotFoundError as exc:
        raise RuntimeError(
            "rclone binary not found in PATH. Ensure rclone is installed."
        ) from exc

    if proc.returncode != 0:
        err_msg = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"rclone lsjson failed on {remote_path}: {err_msg}")

    try:
        items = json.loads(proc.stdout)
        if not isinstance(items, list):
            return []
        items.sort(key=lambda x: str(x.get("Name", "")))
        return items
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Failed to parse rclone output as JSON: {proc.stdout}") from exc


def download_single_parquet(
    remote_path: str,
    filename: str,
    target_path: Path,
    timeout_sec: int = 180,
) -> Path:
    """Download one Parquet file from Google Drive to local target using rclone copyto."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    remote_file = f"{remote_path.rstrip('/')}/{filename}"
    cmd = [
        "rclone",
        "copyto",
        remote_file,
        str(target_path),
    ]
    logger.debug("Downloading %s -> %s", remote_file, target_path)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=SUBPROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Download timed out after {timeout_sec}s for {filename}"
        ) from exc

    if proc.returncode != 0:
        err_msg = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"Failed to download {filename}: {err_msg}")

    if not target_path.is_file() or target_path.stat().st_size == 0:
        raise RuntimeError(f"Downloaded file missing or empty: {target_path}")

    return target_path


def analyze_parquet_file(fpath: Path, source_tag: str) -> dict[str, Any]:
    """Execute read-only DuckDB quality audit against local temporary Parquet file."""
    import duckdb

    fsize = fpath.stat().st_size
    fsize_kb = round(fsize / 1024.0, 2)
    fsize_mb = round(fsize / (1024.0 * 1024.0), 4)

    con = duckdb.connect(database=":memory:")
    safe_path = str(fpath).replace("\\", "/")

    try:
        # Schema verification
        schema_rows = con.execute(
            f"DESCRIBE SELECT * FROM read_parquet('{safe_path}')"
        ).fetchall()
        cols = [r[0] for r in schema_rows]
        time_col = "datetime_ist" if "datetime_ist" in cols else ("timestamp_ist" if "timestamp_ist" in cols else "timestamp_us")

        is_options = "options" in fpath.name.lower() or "underlying" in cols
        is_perps = "perps" in fpath.name.lower() or "bid_p1" in cols

        if is_options:
            overview = con.execute(f"""
                SELECT 
                    COUNT(*) as total_rows,
                    COUNT(DISTINCT {time_col}) as distinct_minutes,
                    MIN({time_col}) as start_ist,
                    MAX({time_col}) as end_ist,
                    SUM(CASE WHEN underlying = 'BTC' THEN 1 ELSE 0 END) as btc_rows,
                    SUM(CASE WHEN underlying = 'ETH' THEN 1 ELSE 0 END) as eth_rows,
                    SUM(CASE WHEN underlying = 'XAUT' THEN 1 ELSE 0 END) as xaut_rows,
                    COUNT(*) - COUNT(DISTINCT timestamp_us || '_' || symbol) as duplicate_rows
                FROM read_parquet('{safe_path}')
            """).fetchone()

            if overview is None or overview[0] == 0:
                raise ValueError(f"Parquet file {fpath.name} contains 0 rows.")

            total_rows = int(overview[0])
            distinct_minutes = int(overview[1])
            start_ist = str(overview[2])
            end_ist = str(overview[3])
            btc_rows = int(overview[4])
            eth_rows = int(overview[5])
            xaut_rows = int(overview[6])
            duplicate_rows = int(overview[7])

            # Expiries breakdown
            expiry_rows = con.execute(f"""
                SELECT DISTINCT expiry_date FROM read_parquet('{safe_path}') ORDER BY expiry_date
            """).fetchall()
            expiry_list = [r[0] for r in expiry_rows if r[0] is not None]

            # Critical column null checks
            strict_cols = [c for c in (time_col, *OPTIONS_STRICT_COLUMNS) if c in cols]
            null_exprs = ", ".join(
                f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END)"
                for col in strict_cols
            )
            null_res = con.execute(f"SELECT {null_exprs} FROM read_parquet('{safe_path}')").fetchone()
            null_summary: dict[str, int] = {}
            if null_res is not None:
                for idx, col in enumerate(strict_cols):
                    null_summary[col] = int(null_res[idx])

            # Also record metric nulls (delta, iv, oi) for telemetry
            metric_cols = [c for c in OPTIONS_METRIC_COLUMNS if c in cols]
            if metric_cols:
                metric_exprs = ", ".join(
                    f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END)"
                    for col in metric_cols
                )
                metric_res = con.execute(f"SELECT {metric_exprs} FROM read_parquet('{safe_path}')").fetchone()
                if metric_res is not None:
                    for idx, col in enumerate(metric_cols):
                        null_summary[col] = int(metric_res[idx])

            total_strict_nulls = sum(null_summary.get(c, 0) for c in strict_cols)
            validation_status = "PASS" if (total_strict_nulls == 0 and duplicate_rows == 0) else "FAIL"

            return {
                "source": source_tag,
                "dataset_type": "options_chain_1m",
                "filename": fpath.name,
                "size_bytes": fsize,
                "size_kb": fsize_kb,
                "size_mb": fsize_mb,
                "total_rows": total_rows,
                "distinct_minutes": distinct_minutes,
                "start_ist": start_ist,
                "end_ist": end_ist,
                "breakdown": {
                    "BTC": btc_rows,
                    "ETH": eth_rows,
                    "XAUT": xaut_rows,
                },
                "distinct_expiries_count": len(expiry_list),
                "expiries": expiry_list[:10],
                "duplicate_rows": duplicate_rows,
                "columns_count": len(cols),
                "critical_nulls": null_summary,
                "validation_status": validation_status,
            }

        elif is_perps:
            overview = con.execute(f"""
                SELECT 
                    COUNT(*) as total_rows,
                    COUNT(DISTINCT {time_col}) as distinct_minutes,
                    MIN({time_col}) as start_ist,
                    MAX({time_col}) as end_ist,
                    SUM(CASE WHEN symbol = 'BTCUSD' THEN 1 ELSE 0 END) as btcusd_rows,
                    SUM(CASE WHEN symbol = 'ETHUSD' THEN 1 ELSE 0 END) as ethusd_rows,
                    SUM(CASE WHEN symbol = 'PAXGUSD' THEN 1 ELSE 0 END) as paxgusd_rows,
                    SUM(CASE WHEN symbol = 'XAUTUSD' THEN 1 ELSE 0 END) as xautusd_rows,
                    COUNT(*) - COUNT(DISTINCT timestamp_us || '_' || symbol) as duplicate_rows
                FROM read_parquet('{safe_path}')
            """).fetchone()

            if overview is None or overview[0] == 0:
                raise ValueError(f"Parquet file {fpath.name} contains 0 rows.")

            total_rows = int(overview[0])
            distinct_minutes = int(overview[1])
            start_ist = str(overview[2])
            end_ist = str(overview[3])
            btcusd_rows = int(overview[4])
            ethusd_rows = int(overview[5])
            paxgusd_rows = int(overview[6])
            xautusd_rows = int(overview[7])
            duplicate_rows = int(overview[8])

            strict_cols = [c for c in (time_col, *PERP_STRICT_COLUMNS) if c in cols]
            null_exprs = ", ".join(
                f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END)"
                for col in strict_cols
            )
            null_res = con.execute(f"SELECT {null_exprs} FROM read_parquet('{safe_path}')").fetchone()
            null_summary = {}
            if null_res is not None:
                for idx, col in enumerate(strict_cols):
                    null_summary[col] = int(null_res[idx])

            total_strict_nulls = sum(null_summary.get(c, 0) for c in strict_cols)
            validation_status = "PASS" if (total_strict_nulls == 0 and duplicate_rows == 0) else "FAIL"

            return {
                "source": source_tag,
                "dataset_type": "perp_l2_1m",
                "filename": fpath.name,
                "size_bytes": fsize,
                "size_kb": fsize_kb,
                "size_mb": fsize_mb,
                "total_rows": total_rows,
                "distinct_minutes": distinct_minutes,
                "start_ist": start_ist,
                "end_ist": end_ist,
                "breakdown": {
                    "BTCUSD": btcusd_rows,
                    "ETHUSD": ethusd_rows,
                    "PAXGUSD": paxgusd_rows,
                    "XAUTUSD": xautusd_rows,
                },
                "duplicate_rows": duplicate_rows,
                "columns_count": len(cols),
                "critical_nulls": null_summary,
                "validation_status": validation_status,
            }

        else:
            # Generic parquet validation
            res = con.execute(f"SELECT COUNT(*) FROM read_parquet('{safe_path}')").fetchone()
            total_rows = int(res[0]) if res else 0
            return {
                "source": source_tag,
                "dataset_type": "generic_parquet",
                "filename": fpath.name,
                "size_bytes": fsize,
                "size_kb": fsize_kb,
                "size_mb": fsize_mb,
                "total_rows": total_rows,
                "columns_count": len(cols),
                "validation_status": "PASS" if total_rows > 0 else "FAIL",
            }
    finally:
        con.close()


def append_audit_records(analysis: dict[str, Any]) -> None:
    """Append analysis to human-readable log and machine-readable JSONL."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    analyzed_at = datetime.now(IST).isoformat(timespec="seconds")
    analysis_record = {
        "analyzed_at_ist": analyzed_at,
        **analysis,
    }

    with JSONL_FILE.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(analysis_record, ensure_ascii=False) + "\n")

    breakdown_str = json.dumps(analysis.get("breakdown", {}))
    log_lines = [
        "=" * 70,
        f"AUDIT ENTRY: [{analysis.get('source', 'GHA')}] {analysis['filename']} | Status: {analysis['validation_status']}",
        f"Analyzed At IST: {analyzed_at}",
        f"Dataset: {analysis.get('dataset_type', 'parquet')} | Size: {analysis['size_bytes']:,} bytes ({analysis['size_kb']} KB)",
        f"Rows: {analysis['total_rows']:,} | Distinct Minutes: {analysis.get('distinct_minutes', 'N/A')}",
        f"Span IST: {analysis.get('start_ist', 'N/A')} -> {analysis.get('end_ist', 'N/A')}",
        f"Breakdown: {breakdown_str}",
        f"Duplicates: {analysis.get('duplicate_rows', 0)} | Critical Nulls: {analysis.get('critical_nulls', {})}",
        "=" * 70,
    ]
    with LOG_FILE.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(log_lines) + "\n")


def run_drive_check(
    remotes: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
    force: bool = False,
    limit: int | None = None,
    temp_dir: Path = DEFAULT_TEMP_DIR,
) -> dict[str, Any]:
    """Scan all Google Drive target folders, find unanalyzed files, process & clean up."""
    state = load_state()
    processed_files = state.get("processed_files", {})
    remotes_to_check = remotes or DEFAULT_REMOTES

    all_pending: list[dict[str, Any]] = []

    for tag, remote_path in remotes_to_check:
        logger.info("Listing Parquet files in [%s] %s...", tag, remote_path)
        try:
            remote_files = list_remote_parquet_files(remote_path)
            logger.info("Found %d total Parquet files in [%s].", len(remote_files), tag)
        except Exception as exc:
            logger.warning("Failed listing [%s] %s: %s", tag, remote_path, exc)
            continue

        for item in remote_files:
            fname = item.get("Name") or item.get("Path")
            if not fname:
                continue
            state_key = f"{tag}:{fname}"
            if force or state_key not in processed_files:
                item_copy = dict(item)
                item_copy["_source_tag"] = tag
                item_copy["_remote_path"] = remote_path
                item_copy["_state_key"] = state_key
                all_pending.append(item_copy)

    if limit is not None and limit > 0:
        all_pending = all_pending[:limit]

    logger.info("Total pending files to audit across all remotes: %d", len(all_pending))

    summary = {
        "pending_count": len(all_pending),
        "dry_run": dry_run,
        "analyzed": [],
    }

    if dry_run:
        logger.info("[DRY-RUN] The following %d files would be audited:", len(all_pending))
        for item in all_pending:
            logger.info(" - [%s] %s (%s bytes)", item["_source_tag"], item.get("Name"), f"{item.get('Size', 0):,}")
        return summary

    if not all_pending:
        logger.info("All Google Drive Parquet files are already up-to-date in state.")
        state["last_run_ist"] = datetime.now(IST).isoformat(timespec="seconds")
        save_state(state)
        return summary

    temp_dir.mkdir(parents=True, exist_ok=True)

    for idx, item in enumerate(all_pending, 1):
        fname = str(item.get("Name"))
        tag = item["_source_tag"]
        remote_path = item["_remote_path"]
        state_key = item["_state_key"]
        local_target = temp_dir / fname

        logger.info(
            "[%d/%d] Downloading & auditing [%s] %s (size: %s bytes)...",
            idx,
            len(all_pending),
            tag,
            fname,
            f"{item.get('Size', 0):,}",
        )

        try:
            download_single_parquet(
                remote_path=remote_path,
                filename=fname,
                target_path=local_target,
            )
            analysis = analyze_parquet_file(local_target, source_tag=tag)
            append_audit_records(analysis)

            if analysis["validation_status"] == "PASS":
                processed_files[state_key] = {
                    "analyzed_at_ist": datetime.now(IST).isoformat(timespec="seconds"),
                    "source": tag,
                    "size_bytes": analysis["size_bytes"],
                    "total_rows": analysis["total_rows"],
                    "validation_status": "PASS",
                }
                summary["analyzed"].append(state_key)
                logger.info(
                    "[PASS] Successfully audited [%s] %s: %d rows (0 nulls/dups)",
                    tag,
                    fname,
                    analysis["total_rows"],
                )
            else:
                logger.error(
                    "[FAIL] Audit failed for [%s] %s: nulls=%s, dups=%d",
                    tag,
                    fname,
                    analysis.get("critical_nulls"),
                    analysis.get("duplicate_rows", 0),
                )
        except Exception:
            logger.exception("Failed processing [%s] %s", tag, fname)
        finally:
            if local_target.is_file():
                try:
                    local_target.unlink()
                    logger.debug("Removed local temporary file: %s", local_target)
                except OSError as err:
                    logger.warning("Could not delete temp file %s: %s", local_target, err)

    state["processed_files"] = processed_files
    state["last_run_ist"] = datetime.now(IST).isoformat(timespec="seconds")
    save_state(state)

    with contextlib.suppress(OSError):
        if temp_dir.is_dir() and not any(temp_dir.iterdir()):
            temp_dir.rmdir()

    logger.info(
        "Drive check complete. %d files audited. State updated at %s.",
        len(summary["analyzed"]),
        STATE_FILE,
    )
    return summary


def main() -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="Zero-disk Google Drive 1m Parquet auditor and quality review engine."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List pending files without downloading or writing logs.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-audit files even if already marked processed in state file.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit maximum number of files to audit in this run.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable DEBUG level logging.",
    )

    args = parser.parse_args()
    configure_logging(verbose=args.verbose)

    try:
        run_drive_check(
            dry_run=args.dry_run,
            force=args.force,
            limit=args.limit,
        )
        return 0
    except Exception as exc:
        logger.error("check_drive_shifts failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
