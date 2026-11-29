"""
scripts/sync_termux_to_drive.py
Incremental Termux-to-Google Drive Synchronization Engine for Delta 1m Unified Data.

Workflow:
1. Reads local watermark from data/termux_sync_state.json (last_synced_timestamp_us).
2. Connects to Termux over SSH (port 8022).
3. Queries max(timestamp_us) from Termux telemetry_1m.db.
4. If new rows exist:
   - Extracts incremental slice (timestamp_us > watermark) into temporary remote slice DB.
   - SCPs the slice to laptop staging.
   - Converts to space-optimized ZSTD Parquet via scripts/export_1m_parquet.py.
   - Uploads Parquet to gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/ via rclone.
   - Verifies upload via rclone check --one-way --size-only.
   - Updates watermark in termux_sync_state.json.
   - Deletes temporary staging files on Termux and laptop.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_STATE_FILE = "data/termux_sync_state.json"
DEFAULT_REMOTE_DB = "/data/data/com.termux/files/home/server/data/telemetry_1m.db"
DEFAULT_DRIVE_DEST = "gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/"


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("sync_termux_to_drive")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
            )
        )
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger


def run_cmd(
    cmd: list[str], timeout: int = 120, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Execute shell command with captured output and timeout."""
    creationflags = 0x08000000 if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        creationflags=creationflags,
    )


def load_state(state_path: Path) -> dict[str, Any]:
    """Load watermark state JSON file."""
    if state_path.exists():
        try:
            with open(state_path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_synced_timestamp_us": 0, "last_sync_datetime_ist": None, "history": []}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    """Save watermark state JSON file."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def sync_termux_to_drive(
    termux_host: str = "termux",
    remote_db: str = DEFAULT_REMOTE_DB,
    drive_dest: str = DEFAULT_DRIVE_DEST,
    state_file: str = DEFAULT_STATE_FILE,
    staging_dir: str = "data/_staging",
    export_dir: str = "exports",
    dry_run: bool = False,
) -> bool:
    logger = setup_logger()
    project_root = Path(__file__).resolve().parent.parent
    state_path = project_root / state_file
    staging_path = project_root / staging_dir
    export_path = project_root / export_dir

    staging_path.mkdir(parents=True, exist_ok=True)
    export_path.mkdir(parents=True, exist_ok=True)

    state = load_state(state_path)
    last_watermark_us = state.get("last_synced_timestamp_us", 0)

    logger.info(f"Connecting to Termux ({termux_host})...")
    logger.info(f"Current Watermark: {last_watermark_us} ({state.get('last_sync_datetime_ist')})")

    # 1. Query Termux remote DB bounds
    check_code = f"""
import sqlite3
try:
    conn = sqlite3.connect('file:{remote_db}?mode=ro', uri=True)
    cur = conn.cursor()
    cur.execute('SELECT max(timestamp_us), count(*) FROM options_chain_1m WHERE timestamp_us > {last_watermark_us};')
    max_ts, cnt = cur.fetchone()
    print(f'MAX:{{max_ts}}|CNT:{{cnt}}')
except Exception as e:
    print(f'ERR:{{e}}')
"""
    b64_check = base64.b64encode(check_code.encode("utf-8")).decode("ascii")

    try:
        res = run_cmd(["ssh", termux_host, f"echo {b64_check} | base64 -d | python3"], timeout=30)
        output = res.stdout.strip()
    except Exception as e:
        logger.error(f"Failed to query Termux database: {e}")
        return False

    if "ERR:" in output or "MAX:" not in output:
        logger.error(f"Termux query returned error: {output}")
        return False

    # Parse response
    parts = output.split("|")
    max_ts_str = parts[0].replace("MAX:", "").strip()
    cnt_str = parts[1].replace("CNT:", "").strip()

    if max_ts_str == "None" or cnt_str == "0":
        logger.info("[OK] Termux database is already fully synced. No new rows found.")
        return True

    new_max_us = int(max_ts_str)
    new_rows = int(cnt_str)
    logger.info(f"New rows available on Termux: {new_rows:,} (New Watermark: {new_max_us})")

    if dry_run:
        logger.info("[DRY RUN] Bypassing extraction and upload steps.")
        return True

    # 2. Extract slice into remote temporary DB
    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    remote_slice_db = f"/data/data/com.termux/files/home/tmp_slice_{stamp}.db"
    local_slice_db = staging_path / f"slice_{stamp}.db"

    logger.info("Extracting incremental slice on Termux...")
    extract_code = f"""
import sqlite3

src = sqlite3.connect('file:{remote_db}?mode=ro', uri=True)
dst = sqlite3.connect('{remote_slice_db}')
dst.execute('PRAGMA journal_mode = OFF;')
dst.execute('PRAGMA synchronous = OFF;')

for tbl in ('options_chain_1m', 'perp_l2_1m'):
    cur = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
    row = cur.fetchone()
    if row and row[0]:
        dst.execute(row[0])
        select_cur = src.execute(
            f"SELECT * FROM {{tbl}} WHERE timestamp_us > {last_watermark_us} AND timestamp_us <= {new_max_us};"
        )
        col_count = len(select_cur.description)
        placeholders = ",".join(["?"] * col_count)
        insert_sql = f"INSERT INTO {{tbl}} VALUES ({{placeholders}})"
        while True:
            batch = select_cur.fetchmany(10000)
            if not batch:
                break
            dst.executemany(insert_sql, batch)

dst.commit()
dst.close()
src.close()
"""
    b64_extract = base64.b64encode(extract_code.encode("utf-8")).decode("ascii")

    try:
        run_cmd(["ssh", termux_host, f"echo {b64_extract} | base64 -d | python3"], timeout=180)
    except Exception as e:
        logger.error(f"Failed to create slice on Termux: {e}")
        return False

    # 3. SCP slice DB to laptop
    logger.info("Pulling incremental slice to laptop staging...")
    try:
        run_cmd(["scp", "-C", f"{termux_host}:{remote_slice_db}", str(local_slice_db)], timeout=180)
    except Exception as e:
        logger.error(f"Failed to transfer slice DB: {e}")
        # Clean remote slice
        run_cmd(["ssh", termux_host, f"rm -f {remote_slice_db}"], check=False)
        return False

    # Clean remote slice immediately
    run_cmd(["ssh", termux_host, f"rm -f {remote_slice_db}"], check=False)

    # 4. Convert slice to max-ZSTD Parquet
    logger.info("Converting slice to max-ZSTD Parquet...")
    try:
        if str(project_root) not in sys.path:
            sys.path.insert(0, str(project_root))
        from scripts.export_1m_parquet import export_sqlite_to_parquet

        meta_list = export_sqlite_to_parquet(
            db_path=local_slice_db,
            output_dir=export_path,
            from_ts_us=last_watermark_us + 1,
            to_ts_us=new_max_us,
        )
    except Exception as e:
        logger.error(f"Parquet conversion failed: {e}")
        if local_slice_db.exists():
            local_slice_db.unlink()
        return False

    if not meta_list:
        logger.warning("No Parquet files generated from slice.")
        if local_slice_db.exists():
            local_slice_db.unlink()
        return False

    # 5. Upload Parquet to Google Drive via Rclone
    logger.info(f"Uploading Parquet files to Google Drive ({drive_dest})...")
    try:
        upload_cmd = [
            "rclone",
            "copy",
            str(export_path),
            drive_dest,
            "--include",
            "*.parquet",
            "-v",
            "--stats-one-line",
        ]
        res = run_cmd(upload_cmd, timeout=300)
        logger.info(f"Rclone copy output: {res.stdout.strip()}")

        # 6. Verify via rclone check
        logger.info("Verifying Drive sync integrity...")
        check_cmd = [
            "rclone",
            "check",
            str(export_path),
            drive_dest,
            "--include",
            "*.parquet",
            "--one-way",
            "--size-only",
        ]
        run_cmd(check_cmd, timeout=120)
        logger.info("[OK] Google Drive upload verified and confirmed identical.")

    except Exception as e:
        logger.error(f"Rclone upload or verification failed: {e}")
        return False

    # 7. Update watermark state
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    state["last_synced_timestamp_us"] = new_max_us
    state["last_sync_datetime_ist"] = now_ist
    state.setdefault("history", []).append(
        {
            "sync_time_ist": now_ist,
            "synced_watermark_us": new_max_us,
            "rows_synced": new_rows,
            "files": [m["file_name"] for m in meta_list],
        }
    )
    # Keep last 50 history entries
    state["history"] = state["history"][-50:]
    save_state(state_path, state)
    logger.info(f"[OK] Watermark updated to {new_max_us} ({now_ist})")

    # 8. Clean local staging slice and verified local export batch files
    if local_slice_db.exists():
        local_slice_db.unlink()

    # Automatically remove local export parquet files that are verified and synced to Drive
    for meta in meta_list:
        p_path = Path(meta["file_path"])
        if p_path.exists():
            try:
                p_path.unlink()
                logger.info(f"[OK] Cleaned verified local export: {p_path.name}")
            except OSError as err:
                logger.warning(f"Could not delete export file {p_path.name}: {err}")

    logger.info("[OK] All temporary staging and export artifacts cleaned cleanly.")

    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync Incremental 1-Minute Delta Data from Termux to Google Drive"
    )
    parser.add_argument("--termux-host", default="termux", help="SSH host alias (default: termux)")
    parser.add_argument("--remote-db", default=DEFAULT_REMOTE_DB, help="Remote SQLite path")
    parser.add_argument("--drive-dest", default=DEFAULT_DRIVE_DEST, help="Target Google Drive path")
    parser.add_argument(
        "--state-file", default=DEFAULT_STATE_FILE, help="Local state watermark file"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Check available rows without syncing"
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    success = sync_termux_to_drive(
        termux_host=args.termux_host,
        remote_db=args.remote_db,
        drive_dest=args.drive_dest,
        state_file=args.state_file,
        dry_run=args.dry_run,
    )
    sys.exit(0 if success else 1)
