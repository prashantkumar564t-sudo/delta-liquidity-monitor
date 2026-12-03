"""Unit tests for reliability and timing-accuracy fixes in delta_1m_unified_collector."""

from __future__ import annotations

import socket
import sqlite3
import time
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from src import delta_1m_unified_collector as collector


def test_http_get_json_dns_error_fast_abort() -> None:
    """DNS socket.gaierror (wrapped in URLError) must abort retries immediately (< 1s)."""
    dns_err = urllib.error.URLError(socket.gaierror(7, "No address associated with hostname"))
    with patch("urllib.request.urlopen", side_effect=dns_err) as mock_open:
        t0 = time.monotonic()
        with pytest.raises(urllib.error.URLError):
            collector.http_get_json("/v2/tickers", timeout=10.0, max_retries=3, backoff_sec=2.0)
        elapsed = time.monotonic() - t0

    assert mock_open.call_count == 1
    assert elapsed < 1.0


def test_run_collector_dns_fast_abort_skips_remaining_endpoints(tmp_path: Path) -> None:
    """When /v2/tickers fails with DNS gaierror, perp L2 calls in the same cycle are skipped."""
    db_path = tmp_path / "test_dns.db"
    dns_err = urllib.error.URLError(socket.gaierror(7, "No address associated with hostname"))

    with patch("urllib.request.urlopen", side_effect=dns_err) as mock_open:
        t0 = time.monotonic()
        collector.run_collector(
            duration_hours=0.0,
            interval_sec=0.0,
            db_path=db_path,
            health_db_arg=str(tmp_path / "missing_health.db"),
            max_ticks=1,
        )
        elapsed = time.monotonic() - t0

    # Only /v2/tickers is attempted; the 4 perp L2 endpoints are skipped for that unreachable cycle
    assert mock_open.call_count == 1
    assert elapsed < 1.0

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT options_count, perp_count, errors_count FROM collector_health_1m"
    ).fetchone()
    conn.close()
    assert row == (0, 0, 5)


def test_should_skip_duplicate_minute_suppression() -> None:
    """Duplicate ticks within the same UTC minute bucket must be suppressed when interval >= 60s."""
    # Minute 1000: t = 60005.0 (second 05 of minute 1000)
    skip1, m1 = collector.should_skip_duplicate_minute(60005.0, None, 60.0)
    assert skip1 is False
    assert m1 == 1000

    # Same minute 1000: t = 60045.0 -> must skip
    skip2, m2 = collector.should_skip_duplicate_minute(60045.0, m1, 60.0)
    assert skip2 is True
    assert m2 == 1000

    # Next minute 1001: t = 60060.1 -> must not skip
    skip3, m3 = collector.should_skip_duplicate_minute(60060.1, m1, 60.0)
    assert skip3 is False
    assert m3 == 1001


def test_sleep_until_deadline_early_stop() -> None:
    """Chunked deadline sleep exits promptly when should_stop() returns True."""
    calls = 0

    def _stop_after_one() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    t0 = time.monotonic()
    collector.sleep_until_deadline(time.time() + 30.0, should_stop=_stop_after_one, chunk_sec=0.05)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
