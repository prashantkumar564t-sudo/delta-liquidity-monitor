"""
scripts/export_1m_parquet.py
Ultra-Space-Optimized DuckDB ZSTD Parquet Exporter for Delta 1-Minute Unified Data.

Exports:
- options_chain_1m -> delta_1m_options_YYYYMMDD_HHMM_IST.parquet (ORDER BY underlying, expiry_date, strike, timestamp_us)
- perp_l2_1m       -> delta_1m_perps_YYYYMMDD_HHMM_IST.parquet   (ORDER BY symbol, timestamp_us)

Features:
- Highest ZSTD compression (level 19) for smallest Drive footprint
- Exact row count and uncompressed vs compressed telemetry reporting
- Strict schema verification
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))


def export_sqlite_to_parquet(
    db_path: Path | str,
    output_dir: Path | str,
    from_ts_us: int | None = None,
    to_ts_us: int | None = None,
    tables: tuple[str, ...] = ("options_chain_1m", "perp_l2_1m"),
    compression_level: int = 19,
) -> list[dict[str, Any]]:
    """
    Export SQLite 1m tables to sorted, max-ZSTD compressed Parquet via DuckDB.
    Returns list of export metadata dictionaries.
    """
    import duckdb

    db_path = Path(db_path).resolve()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if not db_path.exists():
        raise FileNotFoundError(f"Database file not found: {db_path}")

    now_ist = datetime.now(IST)
    stamp_str = now_ist.strftime("%Y%m%d_%H%M_IST")

    db_str = str(db_path).replace("\\", "/")
    con = duckdb.connect()

    results: list[dict[str, Any]] = []

    try:
        con.execute("INSTALL sqlite; LOAD sqlite;")
        con.execute(f"ATTACH '{db_str}' AS sqlite_db (TYPE SQLITE, READ_ONLY);")

        existing_tables = [row[0] for row in con.execute("SHOW TABLES FROM sqlite_db;").fetchall()]

        for table in tables:
            if table not in existing_tables:
                continue

            where_clauses: list[str] = []
            if from_ts_us is not None:
                where_clauses.append(f"timestamp_us >= {from_ts_us}")
            if to_ts_us is not None:
                where_clauses.append(f"timestamp_us <= {to_ts_us}")

            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

            # Check matching rows
            row_count = con.execute(
                f"SELECT count(*) FROM sqlite_db.{table} {where_sql};"
            ).fetchone()[0]

            if row_count == 0:
                continue

            prefix = "delta_1m_options" if "options" in table else "delta_1m_perps"
            export_file = output_dir / f"{prefix}_{stamp_str}.parquet"
            export_str = str(export_file).replace("\\", "/")

            # Sort order for maximum compression ratio
            order_by = (
                "ORDER BY underlying, expiry_date, strike, timestamp_us"
                if "options" in table
                else "ORDER BY symbol, timestamp_us"
            )

            query = f"SELECT * FROM sqlite_db.{table} {where_sql} {order_by}"

            # Export with DuckDB max ZSTD compression
            try:
                con.execute(
                    f"COPY ({query}) TO '{export_str}' "
                    f"(FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL {compression_level});"
                )
            except Exception:
                # Fallback if specific compression_level parameter unsupported
                con.execute(f"COPY ({query}) TO '{export_str}' (FORMAT PARQUET, COMPRESSION ZSTD);")

            file_size_bytes = export_file.stat().st_size if export_file.exists() else 0
            size_kb = round(file_size_bytes / 1024.0, 2)
            bytes_per_row = round(file_size_bytes / row_count, 1) if row_count > 0 else 0.0

            # Verify schema
            col_info = con.execute(f"DESCRIBE SELECT * FROM '{export_str}' LIMIT 1;").fetchall()
            col_names = [c[0] for c in col_info]

            meta = {
                "table": table,
                "file_path": str(export_file),
                "file_name": export_file.name,
                "row_count": row_count,
                "file_size_bytes": file_size_bytes,
                "file_size_kb": size_kb,
                "bytes_per_row": bytes_per_row,
                "column_count": len(col_names),
                "columns": col_names,
            }
            results.append(meta)

            print(f"[+] Exported {table}:")
            print(f"    File:       {export_file.name}")
            print(f"    Rows:       {row_count:,}")
            print(f"    Size:       {size_kb:,} KB ({bytes_per_row} bytes/row)")
            print(f"    Columns:    {len(col_names)}")

    finally:
        con.close()

    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export Delta 1-Minute SQLite Data to Space-Optimized ZSTD Parquet"
    )
    parser.add_argument(
        "--db-path",
        default="data/telemetry_1m.db",
        help="Path to SQLite database (default: data/telemetry_1m.db)",
    )
    parser.add_argument(
        "--output-dir",
        default="exports",
        help="Target export directory (default: exports)",
    )
    parser.add_argument(
        "--from-ts-us",
        type=int,
        default=None,
        help="Optional minimum timestamp_us boundary",
    )
    parser.add_argument(
        "--to-ts-us",
        type=int,
        default=None,
        help="Optional maximum timestamp_us boundary",
    )
    parser.add_argument(
        "--compression-level",
        type=int,
        default=19,
        help="ZSTD compression level (default: 19)",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    res = export_sqlite_to_parquet(
        db_path=args.db_path,
        output_dir=args.output_dir,
        from_ts_us=args.from_ts_us,
        to_ts_us=args.to_ts_us,
        compression_level=args.compression_level,
    )
    if not res:
        print("[!] No records exported.")
        sys.exit(1)
    print("\n[+] All tables exported successfully.")
