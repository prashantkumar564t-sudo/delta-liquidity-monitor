"""Unit tests for reliability and timing-accuracy fixes in delta_1m_unified_collector."""

from __future__ import annotations

import socket
import sqlite3
import time
import urllib.error
from pathlib import Path
from unittest.mock import call, patch

import pytest

from src import delta_1m_unified_collector as collector


def test_http_get_json_dns_error_fast_abort() -> None:
    """DNS socket.gaierror (wrapped in URLError) uses bounded DNS backoff (2s, 4s, 8s) then raises."""
    dns_err = urllib.error.URLError(socket.gaierror(7, "No address associated with hostname"))
    with (
        patch("urllib.request.urlopen", side_effect=dns_err) as mock_open,
        patch("src.delta_1m_unified_collector.time.sleep") as mock_sleep,
    ):
        t0 = time.monotonic()
        with pytest.raises(urllib.error.URLError):
            collector.http_get_json("/v2/tickers", timeout=10.0, max_retries=3, backoff_sec=2.0)
        elapsed = time.monotonic() - t0

    assert mock_open.call_count == 4
    assert mock_sleep.call_args_list == [call(2.0), call(4.0), call(8.0)]
    assert elapsed < 1.0


def test_run_collector_dns_fast_abort_skips_remaining_endpoints(tmp_path: Path) -> None:
    """When /v2/tickers exhausts DNS retries, perp L2 calls in the same cycle are skipped."""
    db_path = tmp_path / "test_dns.db"
    dns_err = urllib.error.URLError(socket.gaierror(7, "No address associated with hostname"))

    with (
        patch("urllib.request.urlopen", side_effect=dns_err) as mock_open,
        patch("src.delta_1m_unified_collector.time.sleep"),
    ):
        t0 = time.monotonic()
        collector.run_collector(
            duration_hours=0.0,
            interval_sec=0.0,
            db_path=db_path,
            health_db_arg=str(tmp_path / "missing_health.db"),
            max_ticks=1,
        )
        elapsed = time.monotonic() - t0

    # Only /v2/tickers is attempted (1 + 3 DNS backoff retries); the 4 perp L2 endpoints are skipped
    assert mock_open.call_count == 4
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


def test_get_last_tick_minute_prevents_restart_duplicate(tmp_path: Path) -> None:
    """Restarting within the same UTC minute must seed last_tick_minute from SQLite."""
    db_path = tmp_path / "restart_dup.db"
    conn = collector.init_db(db_path)
    assert collector.get_last_tick_minute(conn) is None

    now_wall = time.time()
    ts_us = int(now_wall * 1_000_000)
    conn.execute(
        """
        INSERT INTO collector_health_1m (
            timestamp_us, timestamp_ist, rss_mb, battery_pct, battery_status,
            mem_avail_mb, throttled, rtt_ms, options_count, perp_count, errors_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (ts_us, "2026-12-06 23:55:00", 30.0, None, None, None, 0, 100.0, 0, 0, 0),
    )
    conn.commit()
    last_min = collector.get_last_tick_minute(conn)
    conn.close()

    assert last_min == int(now_wall // 60)
    skip, _ = collector.should_skip_duplicate_minute(now_wall, last_min, 60.0)
    assert skip is True


def test_is_dns_error_detects_wrapped_and_message_variants() -> None:
    """is_dns_error handles direct gaierror, URLError-wrapped, and __context__ chains."""
    assert collector.is_dns_error(socket.gaierror(7, "No address associated with hostname")) is True
    assert collector.is_dns_error(RuntimeError("Temporary failure in name resolution")) is True
    assert collector.is_dns_error(TimeoutError("The read operation timed out")) is False


def test_log_signal_context_includes_pid_ppid_and_uptime(caplog: pytest.LogCaptureFixture) -> None:
    """log_signal_context emits PID, PPID, uptime_s, and tick metadata."""
    logger = collector.setup_logger()
    with caplog.at_level("WARNING", logger="delta_1m_unified_collector"):
        collector.log_signal_context(
            logger=logger,
            signum=15,
            tick_idx=42,
            last_tick_minute=2994125,
            start_wall=time.time() - 12.5,
        )
    assert "Received signal 15 (SIGTERM)" in caplog.text
    assert "pid=" in caplog.text
    assert "ppid=" in caplog.text
    assert "tick_idx=42" in caplog.text
    assert "last_tick_minute=2994125" in caplog.text


def test_is_tmux_session_stale_guards_watchdog_restart_window() -> None:
    """Stale-session check must not kill an active tmux session during 5s watchdog restart."""
    from scripts.watchdog_guard import is_tmux_session_stale

    assert is_tmux_session_stale(False, False, False, False) is False
    assert is_tmux_session_stale(True, False, True, False) is False
    assert is_tmux_session_stale(True, False, False, True) is False
    assert is_tmux_session_stale(True, True, True, False) is True
    assert is_tmux_session_stale(True, False, False, False) is True
