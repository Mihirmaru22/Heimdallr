"""Tests for loop failure tracking, capped retries, and backoff bounds."""

from __future__ import annotations

from app.kb.loop_resilience import error_label, safe_backoff_seconds


def test_backoff_caps_at_ten_minutes():
    assert safe_backoff_seconds(0, base=15.0) == 15.0
    assert safe_backoff_seconds(2, base=15.0) == 60.0
    assert safe_backoff_seconds(7, base=15.0) == 600.0
    assert safe_backoff_seconds(12, base=30.0) == 600.0


def test_error_label_normalizes_exceptions_and_http_strings():
    assert error_label("HTTP 429: quota exceeded")[0] == "HTTP 429"
    assert error_label("parse: invalid json")[0] == "parse"
    et, msg = error_label(ValueError("bad row"))
    assert et == "ValueError" and "bad row" in msg
