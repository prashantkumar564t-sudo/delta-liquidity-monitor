#!/usr/bin/env python3
"""15-Minute Lightweight Google Drive Options Chain Watcher.

Periodically queries Google Drive 1m Unified folders (GHA shifts and Termux syncs) via rclone lsjson.
- If no new .parquet files are present, exits immediately with code 0.
- If one or more unanalyzed .parquet files are found, safely acquires
  an execution lock and invokes check_drive_shifts.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
STATE_FILE = DATA_DIR / "drive_monitor_state.json"
WATCHER_LOG = LOGS_DIR / "drive_watcher.log"
LOCK_FILE = LOGS_DIR / "watch_drive.lock"
CHECKER_SCRIPT = PROJECT_ROOT / "scripts" / "check_drive_shifts.py"

DEFAULT_REMOTES = [
    ("GHA", "gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified_GHA/"),
    ("Termux", "gdrive:00_MASTER_WORKSPACE/02_DATA/Delta_Options/1m_Unified/"),
]

MAX_LOCK_AGE_SEC = 900  # 15 minutes max lock age before treating as stale
SUBPROCESS_FLAGS = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW

logger = logging.getLogger("watch_drive_15m")


def configure_logging(verbose: bool = False) -> None:
    """Configure minimal watcher logging."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler(WATCHER_LOG, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(console_handler)
    root.addHandler(file_handler)


def acquire_lock() -> bool:
    """Attempt to acquire a cooperative lock file to prevent overlapping runs."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()

    if LOCK_FILE.is_file():
        try:
            mtime = LOCK_FILE.stat().st_mtime
            age = now - mtime
            if age < MAX_LOCK_AGE_SEC:
                logger.warning(
                    "Active lock found (%s, age=%.1fs < %ds); skipping overlap.",
                    LOCK_FILE.name,
                    age,
                    MAX_LOCK_AGE_SEC,
                )
                return False
            logger.warning(
                "Stale lock found (%s, age=%.1fs >= %ds); breaking lock.",
                LOCK_FILE.name,
                age,
                MAX_LOCK_AGE_SEC,
            )
        except OSError:
            pass

    try:
        LOCK_FILE.write_text(
            f"pid={os.getpid()}\ntime={datetime.now(IST).isoformat()}\n",
            encoding="utf-8",
        )
        return True
    except OSError as exc:
        logger.warning("Could not write lock file: %s", exc)
        return False


def release_lock() -> None:
    """Release lock file cleanly."""
    try:
        if LOCK_FILE.is_file():
            LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def get_known_keys() -> set[str]:
    """Read processed file keys from drive_monitor_state.json."""
    if not STATE_FILE.is_file():
        return set()
    try:
        with STATE_FILE.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
            if isinstance(data, dict):
                processed = data.get("processed_files", {})
                if isinstance(processed, dict):
                    return set(processed.keys())
    except (json.JSONDecodeError, OSError) as exc:
        logger.debug("State file could not be read (%s); treating as empty.", exc)
    return set()


def scan_remotes_for_new_files(
    remotes: list[tuple[str, str]] | None = None,
    timeout_sec: int = 30,
) -> list[str]:
    """List .parquet files across all remotes and return any unanalyzed keys."""
    known = get_known_keys()
    remotes_to_check = remotes or DEFAULT_REMOTES
    new_files: list[str] = []

    for tag, remote_path in remotes_to_check:
        cmd = [
            "rclone",
            "lsjson",
            remote_path,
            "--include",
            "*.parquet",
            "--files-only",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
                creationflags=SUBPROCESS_FLAGS,
            )
        except subprocess.TimeoutExpired:
            logger.warning("rclone lsjson timed out after %ds for [%s]; skipping.", timeout_sec, tag)
            continue
        except FileNotFoundError:
            logger.error("rclone executable not found in PATH.")
            return []

        if proc.returncode != 0:
            logger.warning("rclone lsjson failed for [%s] (code %d)", tag, proc.returncode)
            continue

        try:
            items = json.loads(proc.stdout)
            if isinstance(items, list):
                for item in items:
                    fname = item.get("Name")
                    if fname and str(fname).endswith(".parquet"):
                        state_key = f"{tag}:{fname}"
                        if state_key not in known:
                            new_files.append(state_key)
        except json.JSONDecodeError:
            logger.warning("Failed to parse rclone output as JSON for [%s].", tag)

    return new_files


def run_watcher() -> int:
    """Execute 15-minute watcher workflow."""
    if not acquire_lock():
        return 0

    try:
        logger.debug("Scanning Google Drive remotes for new Parquet files...")
        new_files = scan_remotes_for_new_files()

        if not new_files:
            logger.info("No new Parquet files pending on Google Drive (clean exit 0).")
            return 0

        logger.info(
            "Found %d new Parquet file(s) across Drive remotes: %s. Invoking check_drive_shifts.py...",
            len(new_files),
            ", ".join(new_files),
        )

        cmd = [sys.executable, str(CHECKER_SCRIPT)]
        proc = subprocess.run(cmd, check=False, creationflags=SUBPROCESS_FLAGS)
        logger.info("check_drive_shifts.py finished with return code %d.", proc.returncode)
        return proc.returncode

    finally:
        release_lock()


def main() -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="Lightweight 15-minute Google Drive Parquet shift watcher."
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose DEBUG logging.",
    )

    args = parser.parse_args()
    configure_logging(verbose=args.verbose)

    return run_watcher()


if __name__ == "__main__":
    sys.exit(main())
